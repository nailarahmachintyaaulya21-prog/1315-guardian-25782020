
import csv

import os

import re

import time

import yaml

import subprocess



from datetime import datetime

from concurrent.futures import ThreadPoolExecutor

from netmiko import ConnectHandler



# Configuration


with open("desired_state.yaml") as f:

    policy = yaml.safe_load(f)



with open("inventory.yaml") as f:

    inventory = yaml.safe_load(f)



xyz = str(policy["npm_xyz"])

syslog_server = policy["syslog_server"]

router_policy = policy["router_policy"]

switch_policy = policy["switch_policy"]



poll_interval = policy["guardian"]["poll_interval"]

max_heal_attempts = policy["guardian"]["max_heal_attempts"]



PLAYBOOK = "deploy_golden.yaml"

CSV_FILE = f"monitoring_log_{xyz}.csv"

REPORT_FILE = f"incident_report_{xyz}.md"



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



CSV_HEADER = [

    "timestamp", "cycle", "device", "code",

    "item", "expected", "actual", "status", "action"

]



if not os.path.exists(CSV_FILE) or os.path.getsize(CSV_FILE) == 0:

    with open(CSV_FILE, "w", newline="") as f:

        csv.writer(f).writerow(CSV_HEADER)





def check_hostname(conn, dev):

    expected = f'{dev["name"]}-{xyz}'

    actual = re.sub(r"[#>]\s*$", "", conn.find_prompt().strip())

    return {

        "code": "GS-01", "item": "hostname",

        "expected": expected, "actual": actual,

        "status": "COMPLIANT" if actual == expected else "DRIFT"

    }





def check_syslog(conn, dev):

    expected = f"logging host {syslog_server}"

    output = conn.send_command(

        "show running-config | include logging host"

    )

    actual = expected if expected in output.splitlines() else "missing"

    return {

        "code": "GS-02", "item": "syslog",

        "expected": expected, "actual": actual,

        "status": "COMPLIANT" if actual == expected else "DRIFT"

    }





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

        interface_status = parts[-2] if len(parts) >= 3 else "unknown"

        protocol = parts[-1] if len(parts) >= 3 else "unknown"



        description = re.search(

            r"^\s*description\s+(.+)$", config, re.MULTILINE

        )

        actual_desc = description.group(1).strip() if description else "missing"



        actual = (

            f"IP={ip}, status={interface_status}/{protocol}, "

            f"description={actual_desc}"

        )



        status = (

            "COMPLIANT"

            if ip == loop["ip"]

            and interface_status == "up"

            and protocol == "up"

            and actual_desc == loop["description"]

            else "DRIFT"

        )



    return {

        "code": "GS-03", "item": name,

        "expected": f'{loop["ip"]}/32, up/up, {loop["description"]}',

        "actual": actual, "status": status

    }





def check_vlan(conn, dev):

    vlan = switch_policy["vlan"]

    output = conn.send_command("show vlan brief")

    found = None



    for line in output.splitlines():

        match = re.match(rf"^\s*{vlan['id']}\s+(\S+)", line)

        if match:

            found = match.group(1)

            break



    actual = found if found else "missing"

    return {

        "code": "GS-04", "item": f"VLAN {vlan['id']}",

        "expected": vlan["name"], "actual": actual,

        "status": "COMPLIANT" if actual == vlan["name"] else "DRIFT"

    }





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

            ("GS-03", "Loopback20")

        ] if dev["role"] == "routers" else [

            ("GS-01", "hostname"),

            ("GS-02", "syslog"),

            ("GS-04", "VLAN 520")

        ]



        checks = [{

            "code": code,

            "item": item,

            "expected": "reachable device",

            "actual": "SSH connection failed",

            "status": "UNREACHABLE"

        } for code, item in codes]



    return dev["name"], checks





def poll_all():

    with ThreadPoolExecutor(max_workers=7) as pool:

        return list(pool.map(poll_device, devices))





def run_ansible(hosts):

    limit = ",".join(sorted(hosts))

    command = [

        "ansible-playbook",

        "-i", "inventory.yaml",

        PLAYBOOK,

        "--limit", limit

    ]



    print(f"[AUTO-HEAL] Command: {' '.join(command)}")



    try:

        result = subprocess.run(

            command,

            capture_output=True,

            text=True,

            timeout=90

        )

        output = result.stdout + "\n" + result.stderr

        print(output)

        return result.returncode, output



    except subprocess.TimeoutExpired as error:

        output = str(error)

        print("[AUTO-HEAL] TIMEOUT")

        return 124, output





def write_report(lines):

    with open(REPORT_FILE, "a") as f:

        f.write("\n".join(lines) + "\n")





def main():

    cycle = 0

    incident = None

    attempts = 0

    escalated = False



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

            rows = []

            drift_hosts = set()

            unreachable_hosts = set()



            for name, checks in results:

                for check in checks:

                    status = check["status"]



                    if status == "COMPLIANT":

                        print(f"[OK] {name} {check['code']} {check['item']}")

                    elif status == "DRIFT":

                        print(f"[DRIFT] {name} {check['code']} {check['item']}: {check['actual']}")

                        drift_hosts.add(name)

                    else:

                        print(f"[UNREACHABLE] {name} {check['code']} {check['item']}")

                        unreachable_hosts.add(name)



                    rows.append([

                        timestamp, cycle, name, check["code"],

                        check["item"], check["expected"], check["actual"],

                        status, "NONE"

                    ])



            if drift_hosts and incident is None:

                incident = {

                    "start": time.time(),

                    "detected": timestamp,

                    "devices": set()

                }

                attempts = 0

                escalated = False

                write_report([

                    f"\n## Incident detected: {timestamp}",

                    f"Cycle: {cycle}"

                ])



            if incident:

                incident["devices"].update(drift_hosts)



                heal_hosts = drift_hosts - unreachable_hosts



                if drift_hosts and attempts < max_heal_attempts and heal_hosts:

                    attempts += 1

                    print(

                        f"[AUTO-HEAL] Attempt {attempts}/"

                        f"{max_heal_attempts}: {sorted(heal_hosts)}"

                    )



                    for row in rows:

                        if row[2] in heal_hosts and row[7] == "DRIFT":

                            row[8] = "TRIGGER_ANSIBLE"



                    exit_code, output = run_ansible(heal_hosts)



                    write_report([

                        f"\n### Attempt {attempts}",

                        f"Devices: {', '.join(sorted(heal_hosts))}",

                        f"Exit code: {exit_code}",

                        "```text",

                        output,

                        "```"

                    ])



                elif drift_hosts and attempts >= max_heal_attempts and not escalated:

                    escalated = True

                    print("[ESCALATE] Maximum healing attempts reached.")

                    write_report([

                        "\n### ESCALATE",

                        f"Maximum attempts reached: {attempts}",

                        f"Devices: {', '.join(sorted(drift_hosts))}"

                    ])



            with open(CSV_FILE, "a", newline="") as f:

                csv.writer(f).writerows(rows)



            elapsed = time.time() - start

            print(f"polled {len(devices)} devices in {elapsed:.2f}s")



            # Verify after healing in the next monitoring cycle


            if incident and not drift_hosts and not unreachable_hosts:

                recovery = time.time() - incident["start"]

                print(f"[RECOVERED] Incident resolved in {recovery:.2f}s")



                write_report([

                    "\n### VERIFIED RECOVERED",

                    f"Detected: {incident['detected']}",

                    f"Recovered: {timestamp}",

                    f"Recovery time: {recovery:.2f} seconds",

                    f"Devices: {', '.join(sorted(incident['devices']))}"

                ])



                incident = None

                attempts = 0

                escalated = False



            remaining = max(0, poll_interval - (time.time() - start))

            time.sleep(remaining)



    except KeyboardInterrupt:

        print("\n[GUARDIAN] Monitoring stopped by user.")

        print(f"CSV saved: {CSV_FILE}")

        print(f"Report saved: {REPORT_FILE}")





if __name__ == "__main__":

    main()

