import csv
import os
import re
import time
import yaml
import subprocess

from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from netmiko import ConnectHandler

# LOAD CONFIGURATION
with open("desired_state.yaml") as f:
    policy = yaml.safe_load(f)

with open("inventory.yaml") as f:
    inventory = yaml.safe_load(f)

xyz = str(policy["npm_xyz"])
syslog_server = policy["syslog_server"]
router_policy = policy["router_policy"]
switch_policy = policy["switch_policy"]

poll_interval = policy["guardian"]["poll_interval"]
max_attempts = policy["guardian"]["max_heal_attempts"]

PLAYBOOK = "deploy_golden.yaml"
INVENTORY_FILE = "inventory.yaml"

CSV_FILE = f"monitoring_log_{xyz}.csv"
REPORT_FILE = f"incident_report_{xyz}.md"

# LOAD DEVICES
global_vars = inventory["all"]["vars"]
devices = []

for group_name in ("routers", "switches"):
    group = inventory["all"]["children"][group_name]

    for name, settings in group["hosts"].items():
        devices.append({
            "name": name,
            "role": group_name,
            "host": settings["ansible_host"],
            "username": global_vars["ansible_user"],
            "password": global_vars["ansible_password"],
            "secret": global_vars["ansible_become_password"],
        })

# CSV
CSV_HEADER = [
    "timestamp", "cycle", "device", "code",
    "item", "expected", "actual", "status", "action"
]

if not os.path.exists(CSV_FILE) or os.path.getsize(CSV_FILE) == 0:
    with open(CSV_FILE, "w", newline="") as f:
        csv.writer(f).writerow(CSV_HEADER)


def write_report(lines):
    with open(REPORT_FILE, "a") as f:
        for line in lines:
            f.write(str(line) + "\n")


def save_csv(rows):
    with open(CSV_FILE, "a", newline="") as f:
        csv.writer(f).writerows(rows)


# CHECK HOSTNAME
def check_hostname(conn, dev):
    expected = f'{dev["name"]}-{xyz}'
    prompt = conn.find_prompt().strip()
    actual = re.sub(r"[#>]\s*$", "", prompt).strip()

    return {
        "code": "GS-01",
        "item": "hostname",
        "expected": expected,
        "actual": actual,
        "status": "COMPLIANT" if actual == expected else "DRIFT"
    }


# CHECK SYSLOG
def check_syslog(conn, dev):
    expected = f"logging host {syslog_server}"

    output = conn.send_command(
        "show running-config | include logging host"
    )

    actual = expected if expected in output.splitlines() else "missing"

    return {
        "code": "GS-02",
        "item": "syslog",
        "expected": expected,
        "actual": actual,
        "status": "COMPLIANT" if actual == expected else "DRIFT"
    }


# CHECK LOOPBACK
def check_loopback(conn, dev):
    loop = router_policy["loopback"]
    name = loop["name"]

    brief = conn.send_command(
        f"show ip interface brief | include {name}"
    )

    config = conn.send_command(
        f"show running-config interface {name}"
    )

    if not brief.strip():
        actual = "missing"
        status = "DRIFT"
    else:
        parts = brief.split()
        ip = parts[1] if len(parts) > 1 else "unknown"
        int_status = parts[-2] if len(parts) >= 3 else "unknown"
        protocol = parts[-1] if len(parts) >= 3 else "unknown"

        description = re.search(
            r"^\s*description\s+(.+)$",
            config,
            re.MULTILINE
        )

        actual_desc = description.group(1).strip() if description else "missing"

        actual = (
            f"IP={ip}, status={int_status}/{protocol}, "
            f"description={actual_desc}"
        )

        status = (
            "COMPLIANT"
            if ip == loop["ip"]
            and int_status == "up"
            and protocol == "up"
            and actual_desc == loop["description"]
            else "DRIFT"
        )

    return {
        "code": "GS-03",
        "item": name,
        "expected": (
            f'{loop["ip"]}/32, up/up, {loop["description"]}'
        ),
        "actual": actual,
        "status": status
    }


# CHECK VLAN
def check_vlan(conn, dev):
    vlan_id = switch_policy["vlan"]["id"]
    vlan_name = switch_policy["vlan"]["name"]

    output = conn.send_command("show vlan brief")
    found = None

    for line in output.splitlines():
        match = re.match(rf"^\s*{vlan_id}\s+(\S+)", line)
        if match:
            found = match.group(1)
            break

    actual = found if found else "missing"

    return {
        "code": "GS-04",
        "item": f"VLAN {vlan_id}",
        "expected": vlan_name,
        "actual": actual,
        "status": "COMPLIANT" if actual == vlan_name else "DRIFT"
    }


# POLL ONE DEVICE
def poll_device(dev):
    checks = []

    try:
        connection_data = {
            "device_type": "cisco_ios",
            "host": dev["host"],
            "username": dev["username"],
            "password": dev["password"],
            "secret": dev["secret"],
            "conn_timeout": 10,
            "auth_timeout": 10,
            "banner_timeout": 10,
        }

        with ConnectHandler(**connection_data) as conn:
            conn.enable()

            checks.append(check_hostname(conn, dev))
            checks.append(check_syslog(conn, dev))

            if dev["role"] == "routers":
                checks.append(check_loopback(conn, dev))
            else:
                checks.append(check_vlan(conn, dev))

    except Exception as error:
        print(f"[ERROR] {dev['name']}: {error}")

        codes = [
            ("GS-01", "hostname"),
            ("GS-02", "syslog"),
        ]

        if dev["role"] == "routers":
            codes.append(("GS-03", router_policy["loopback"]["name"]))
        else:
            codes.append(("GS-04", f"VLAN {switch_policy['vlan']['id']}"))

        checks = [
            {
                "code": code,
                "item": item,
                "expected": "reachable device",
                "actual": "SSH connection failed",
                "status": "UNREACHABLE"
            }
            for code, item in codes
        ]

    return dev["name"], checks


# POLL DEVICES IN PARALLEL
def poll_all(selected=None):
    selected = selected or devices

    with ThreadPoolExecutor(max_workers=min(7, len(selected))) as pool:
        return list(pool.map(poll_device, selected))


def get_drift_devices(results):
    affected = []

    for name, checks in results:
        if any(c["status"] in ("DRIFT", "UNREACHABLE") for c in checks):
            affected.append(name)

    return affected


def print_results(results):
    for name, checks in results:
        for check in checks:
            status = check["status"]

            if status == "COMPLIANT":
                print(f"[OK] {name} {check['code']} {check['item']}")
            elif status == "DRIFT":
                print(
                    f"[DRIFT] {name} {check['code']} "
                    f"{check['item']}: {check['actual']}"
                )
            else:
                print(f"[UNREACHABLE] {name} {check['code']} {check['item']}")


def log_results(results, timestamp, cycle, action="NONE"):
    rows = []

    for name, checks in results:
        for check in checks:
            rows.append([
                timestamp,
                cycle,
                name,
                check["code"],
                check["item"],
                check["expected"],
                check["actual"],
                check["status"],
                action
            ])

    save_csv(rows)


# RUN AUTO-HEAL
def run_heal(affected):
    limit = ",".join(sorted(affected))

    command = [
        "ansible-playbook",
        "-i", INVENTORY_FILE,
        PLAYBOOK,
        "--limit", limit,
        "-f", "1"
    ]

    print(f"[AUTO-HEAL] Command: {' '.join(command)}")

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=180
    )

    if result.stdout:
        print(result.stdout)

    if result.stderr:
        print(result.stderr)

    return result.returncode == 0


# MAIN GUARDIAN
def main():
    cycle = 0
    incident = False
    attempts = 0
    escalated = False
    affected_devices = set()
    incident_start = None

    print(
        f"[GUARDIAN-{xyz}] monitoring "
        f"{', '.join(d['name'] for d in devices)} "
        f"every {poll_interval}s"
    )

    try:
        while True:
            start = time.time()
            cycle += 1
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            print(f"\n[{timestamp}] === cycle {cycle} ===")

            results = poll_all()
            print_results(results)

            drift = get_drift_devices(results)

            if drift:
                if not incident:
                    incident = True
                    attempts = 0
                    escalated = False
                    incident_start = time.time()
                    affected_devices = set()

                    write_report([
                        "",
                        f"## Incident detected: {timestamp}",
                        f"Cycle: {cycle}"
                    ])

                affected_devices.update(drift)

                if not escalated and attempts < max_attempts:
                    attempts += 1

                    print(
                        f"[AUTO-HEAL] Attempt {attempts}/{max_attempts}: "
                        f"{sorted(affected_devices)}"
                    )

                    write_report([
                        f"- Attempt {attempts}/{max_attempts}",
                        f"- Affected devices: {sorted(affected_devices)}"
                    ])

                    run_heal(sorted(affected_devices))

                    # VERIFY AFTER HEAL
                    verify_devices = [
                        d for d in devices
                        if d["name"] in affected_devices
                    ]

                    print("[VERIFY] Checking recovered devices...")

                    verified = poll_all(verify_devices)
                    print_results(verified)

                    verify_drift = get_drift_devices(verified)
                    verify_timestamp = datetime.now().strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )

                    if not verify_drift:
                        recovery = time.time() - incident_start

                        print(
                            f"[RECOVERED] {', '.join(sorted(affected_devices))}"
                        )
                        print(
                            f"[VERIFIED_RECOVERED] All affected devices compliant"
                        )
                        print(f"Time to recover: {recovery:.2f}s")

                        log_results(
                            verified,
                            verify_timestamp,
                            cycle,
                            "VERIFIED_RECOVERED"
                        )

                        write_report([
                            "",
                            "### VERIFIED RECOVERED",
                            f"- Timestamp: {verify_timestamp}",
                            f"- Devices: {sorted(affected_devices)}",
                            f"- Time to recover: {recovery:.2f} seconds",
                            "- Status: RECOVERED"
                        ])

                        incident = False
                        attempts = 0
                        escalated = False
                        affected_devices = set()
                        incident_start = None

                    else:
                        print(
                            f"[VERIFY] Still DRIFT: {verify_drift}"
                        )

                        log_results(
                            verified,
                            verify_timestamp,
                            cycle,
                            "AUTO-HEAL"
                        )

                        write_report([
                            f"- Verification failed: {verify_drift}"
                        ])

                elif attempts >= max_attempts and not escalated:
                    escalated = True

                    print(
                        f"[ESCALATE] Maximum {max_attempts} attempts reached"
                    )
                    print(
                        f"[ESCALATE] Devices: {sorted(affected_devices)}"
                    )

                    write_report([
                        "",
                        "### ESCALATED",
                        f"- Attempts: {attempts}",
                        f"- Devices: {sorted(affected_devices)}",
                        f"- Timestamp: {timestamp}"
                    ])

            else:
                if not incident:
                    print("[GUARDIAN] All devices compliant.")

            action = "DRIFT" if drift else "NONE"
            log_results(results, timestamp, cycle, action)

            elapsed = time.time() - start
            print(
                f"polled {len(devices)} devices in {elapsed:.2f}s"
            )

            time.sleep(max(0, poll_interval - elapsed))

    except KeyboardInterrupt:
        print("\n[GUARDIAN] Monitoring stopped by user.")
        print(f"CSV saved: {CSV_FILE}")
        print(f"Report saved: {REPORT_FILE}")


if __name__ == "__main__":
    main()
