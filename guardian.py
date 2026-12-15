import csv
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import yaml
from netmiko import ConnectHandler

INVENTORY_FILE = "inventory.yaml"
DESIRED_STATE_FILE = "desired_state.yaml"
PLAYBOOK = "deploy_golden.yaml"


def load_yaml(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def parse_devices(inv_data):
    devices = []
    all_sec = inv_data.get("all", {}) if isinstance(inv_data, dict) else {}
    base_vars = all_sec.get("vars", {}) if isinstance(all_sec.get("vars"), dict) else {}

    def walk_group(group_obj, role_hint=None, cur_vars=None):
        if not isinstance(group_obj, dict):
            return
        merged = dict(cur_vars or {})
        if isinstance(group_obj.get("vars"), dict):
            merged.update(group_obj["vars"])

        hosts = group_obj.get("hosts")
        if isinstance(hosts, dict):
            for h_name, h_cfg in hosts.items():
                cfg = dict(merged)
                if isinstance(h_cfg, dict):
                    cfg.update(h_cfg)

                name_str = str(h_name).strip()
                role = str(cfg.get("role") or role_hint or "").strip().lower()
                if not role:
                    role = "router" if name_str.lower().startswith("r") else "switch"
                os_type = str(cfg.get("ansible_network_os") or cfg.get("device_type") or "cisco_ios").strip().lower()
                netmiko_type = "cisco_ios" if "ios" in os_type else os_type
                pwd = str(cfg.get("ansible_password") or cfg.get("password") or "")
                secret = str(cfg.get("ansible_become_password") or cfg.get("secret") or pwd)

                devices.append({
                    "name": name_str,
                    "role": role,
                    "netmiko": {
                        "device_type": netmiko_type,
                        "host": str(cfg.get("ansible_host") or cfg.get("host") or "").strip(),
                        "username": str(cfg.get("ansible_user") or cfg.get("username") or "admin").strip(),
                        "password": pwd,
                        "secret": secret,
                        "port": int(cfg.get("ansible_port") or cfg.get("port") or 22),
                    },
                })

        children = group_obj.get("children")
        if isinstance(children, dict):
            for c_name, c_cfg in children.items():
                cname_l = str(c_name).lower()
                c_role = role_hint
                if "router" in cname_l:
                    c_role = "router"
                elif "switch" in cname_l:
                    c_role = "switch"
                walk_group(c_cfg, role_hint=c_role, cur_vars=merged)
    walk_group(all_sec, role_hint=None, cur_vars=base_vars)
    return devices


def check_hostname(prompt_text, dev_name, xyz):
    expected = dev_name if dev_name.endswith(f"-{xyz}") else f"{dev_name}-{xyz}"
    actual = (prompt_text or "").strip().rstrip("#>").strip()
    ok = actual == expected
    return {
        "code": "GS-01",
        "item": "hostname",
        "expected": expected,
        "actual": actual or "missing",
        "status": "COMPLIANT" if ok else "DRIFT",
    }


def check_syslog(running_cfg, syslog_ip):
    expected = f"logging host {syslog_ip}".strip()
    lines = [ln.strip() for ln in (running_cfg or "").splitlines()]
    found = any(ln == expected or ln.startswith(f"{expected} ") for ln in lines)
    return {
        "code": "GS-02",
        "item": "syslog",
        "expected": expected,
        "actual": expected if found else "missing",
        "status": "COMPLIANT" if found else "DRIFT",
    }


def check_loopback(conn, router_policy, xyz):
    lb_cfg = router_policy.get("loopback", {}) or {}
    lb_name = str(lb_cfg.get("name", "Loopback11")).strip()
    lb_ip = str(lb_cfg.get("ip", "10.11.11.1")).strip()
    lb_desc = str(lb_cfg.get("description", f"PROTECTED_BY_GUARDIAN_{xyz}")).strip()

    expected = f"up + {lb_ip} + {lb_desc}"
    out_int = conn.send_command(f"show interfaces {lb_name}") or ""
    out_ip = conn.send_command(f"show ip interface brief {lb_name}") or ""

    is_up = ("line protocol is up" in out_int.lower()) or (" up " in out_ip.lower())
    has_ip = lb_ip in out_ip
    has_desc = lb_desc in out_int

    ok = is_up and has_ip and has_desc
    problems = []
    if not is_up:
        problems.append("shutdown")
    if not has_ip:
        problems.append("missing ip")
    if not has_desc:
        problems.append("wrong/missing description")

    return {
        "code": "GS-03",
        "item": lb_name,
        "expected": expected,
        "actual": expected if ok else ", ".join(problems),
        "status": "COMPLIANT" if ok else "DRIFT",
    }


def check_vlan(conn, switch_policy, xyz):
    vlan_cfg = switch_policy.get("critical_vlan", {}) or {}
    vlan_id = str(vlan_cfg.get("id", 511)).strip()
    req_name = str(vlan_cfg.get("name", f"GUARDIAN_{xyz}")).strip()
    variants = {req_name, req_name.replace(" ", "_"), req_name.replace("_", " ")}

    expected = f"VLAN {vlan_id} ({req_name})"
    out = conn.send_command(f"show vlan id {vlan_id}") or ""

    actual = "missing"
    ok = False
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0] == vlan_id:
            found_name = parts[1] if len(parts) > 1 else ""
            is_active = "active" in line.lower()
            if is_active and (found_name in variants or req_name in line):
                ok = True
                actual = f"VLAN {vlan_id} ({found_name or req_name})"
            else:
                actual = f"VLAN {vlan_id} ({found_name or 'missing/invalid'})"
            break

    return {
        "code": "GS-04",
        "item": f"VLAN {vlan_id}",
        "expected": expected,
        "actual": actual,
        "status": "COMPLIANT" if ok else "DRIFT",
    }


def poll_device(dev, policy):
    xyz = str(policy.get("npm_xyz", "011")).strip()
    syslog_ip = str(policy.get("syslog_server", "")).strip()
    router_policy = policy.get("router_policy", {}) or {}
    switch_policy = policy.get("switch_policy", {}) or {}

    try:
        with ConnectHandler(**dev["netmiko"]) as conn:
            if conn.check_enable_mode() is False:
                conn.enable()

            prompt = conn.find_prompt()
            run_cfg = conn.send_command("show running-config | include ^logging host") or ""

            checks = [
                check_hostname(prompt, dev["name"], xyz),
                check_syslog(run_cfg, syslog_ip),
            ]
            if dev["role"] == "router":
                checks.append(check_loopback(conn, router_policy, xyz))
            else:
                checks.append(check_vlan(conn, switch_policy, xyz))

        return dev["name"], checks, None
    except Exception as exc:
        return dev["name"], None, str(exc)


def poll_all(devices, policy, max_workers=7):
    results_map = {}
    workers = max(1, min(int(max_workers), len(devices) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(poll_device, d, policy): d["name"] for d in devices}
        for fut in as_completed(futures):
            d_name, chks, err = fut.result()
            results_map[d_name] = (chks, err)
    return [results_map[d["name"]] for d in devices]

def run_ansible(hosts, playbook=PLAYBOOK, inventory=INVENTORY_FILE, timeout=300):
    limit_str = ",".join(hosts)
    cmd = [
        "ansible-playbook",
        "-i",
        inventory,
        playbook,
        "--limit",
        limit_str,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        recap = stdout.split("PLAY RECAP")[-1].strip() if "PLAY RECAP" in stdout else (stderr.strip() or stdout.strip())
        return proc.returncode, recap
    except subprocess.TimeoutExpired as exc:
        return 124, f"TIMEOUT after {timeout}s: {exc}"


def ensure_report_header(report_path, xyz):
    if not os.path.exists(report_path) or os.path.getsize(report_path) == 0:
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(f"# Autonomous Network Guardian Incident Report ({xyz})\n\n")


def append_report(report_path, text):
    with open(report_path, "a", encoding="utf-8") as f:
        f.write(text + "\n")


def format_detection_table(drifted_rows):
    lines = [
        "| Device | Code | Item | Expected | Actual |",
        "|---|---|---|---|---|",
    ]
    for r in drifted_rows:
        lines.append(
            f"| {r['device']} | {r['code']} | {r['item']} | {r['expected']} | {r['actual']} |"
        )
    return "\n".join(lines)


def init_csv(csv_path):
    need_header = not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if need_header:
            writer.writerow([
                "timestamp",
                "cycle",
                "device",
                "code",
                "item",
                "expected",
                "actual",
                "status",
                "action",
            ])


def write_csv_rows(csv_path, rows):
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        for r in rows:
            writer.writerow([
                r["timestamp"],
                r["cycle"],
                r["device"],
                r["code"],
                r["item"],
                r["expected"],
                r["actual"],
                r["status"],
                r["action"],
            ])


def main():
    policy = load_yaml(DESIRED_STATE_FILE)
    inv_data = load_yaml(INVENTORY_FILE)
    devices = parse_devices(inv_data)

    xyz = str(policy.get("npm_xyz", "011")).strip()
    guardian_cfg = policy.get("guardian", {}) or {}
    poll_interval = int(guardian_cfg.get("poll_interval", 15))
    max_heal_attempts = int(guardian_cfg.get("max_heal_attempts", 3))

    csv_path = f"monitoring_log_{xyz}.csv"
    report_path = f"incident_report_{xyz}.md"
    init_csv(csv_path)
    ensure_report_header(report_path, xyz)
    names_str = ", ".join(d["name"] for d in devices)
    print(f"[GUARDIAN-{xyz}] monitoring {names_str} every {poll_interval}s")

    cycle = 0
    incident_counter = 0
    open_incident = None
    previously_drifted_keys = set()

    try:
        while True:
            cycle += 1
            t0 = time.monotonic()
            now_dt = datetime.now()
            ts = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            print(f"\n[{ts}] === cycle {cycle} ===")
            polled = poll_all(devices, policy, max_workers=len(devices) or 7)

            cycle_rows = []
            drifted_devices = []
            drifted_details = []
            any_drift = False
            any_unreachable = False

            for dev, (checks, err) in zip(devices, polled):
                dev_name = dev["name"]
                if err or not checks:
                    any_unreachable = True
                    print(f"[UNREACHABLE] {dev_name}: {err}")
                    cycle_rows.append({
                        "timestamp": ts,
                        "cycle": cycle,
                        "device": dev_name,
                        "code": "CONN",
                        "item": "ssh",
                        "expected": "reachable",
                        "actual": "unreachable",
                        "status": "UNREACHABLE",
                        "action": "NONE",
                    })
                else:
                    for chk in checks:
                        key = (dev_name, chk["code"], chk["item"])
                        is_drift = chk["status"] == "DRIFT"
                        if is_drift:
                            any_drift = True
                            if dev_name not in drifted_devices:
                                drifted_devices.append(dev_name)
                            drifted_details.append({
                                "device": dev_name,
                                "code": chk["code"],
                                "item": chk["item"],
                                "expected": chk["expected"],
                                "actual": chk["actual"],
                            })
                            action = "TRIGGER_ANSIBLE"
                            tag = "[DRIFT]"
                        else:
                            if key in previously_drifted_keys:
                                action = "VERIFIED_RECOVERED"
                            else:
                                action = "NONE"
                            tag = "[OK]"
                        print(
                            f"{tag} {dev_name} {chk['code']} {chk['item']}: "
                            f"expected {chk['expected']}, actual {chk['actual']}"
                        )
                        cycle_rows.append({
                            "timestamp": ts,
                            "cycle": cycle,
                            "device": dev_name,
                            "code": chk["code"],
                            "item": chk["item"],
                            "expected": chk["expected"],
                            "actual": chk["actual"],
                            "status": chk["status"],
                            "action": action,
                        })
            write_csv_rows(csv_path, cycle_rows)

            if any_drift:
                if open_incident is None:
                    incident_counter += 1
                    open_incident = {
                        "id": incident_counter,
                        "start_dt": now_dt,
                        "start_ts": ts,
                        "attempts": 0,
                        "escalated_reported": False,
                    }
                    det_table = format_detection_table(drifted_details)
                    append_report(
                        report_path,
                        f"## Incident #{open_incident['id']} - detected {ts} (cycle {cycle})\n\n{det_table}\n",
                    )
                if open_incident["attempts"] < max_heal_attempts:
                    open_incident["attempts"] += 1
                    att = open_incident["attempts"]
                    print(
                        f"[AUTO-HEAL] attempt {att}/{max_heal_attempts}: "
                        f"{PLAYBOOK} --limit {','.join(drifted_devices)}"
                    )
                    rc, recap = run_ansible(drifted_devices, playbook=PLAYBOOK, inventory=INVENTORY_FILE)
                    print(f"PLAY RECAP\n{recap}\n(exit code: {rc})")
                    append_report(
                        report_path,
                        f"### Remediation attempt {att}/{max_heal_attempts} ({ts})\n"
                        f"- Command: `ansible-playbook -i {INVENTORY_FILE} {PLAYBOOK} --limit {','.join(drifted_devices)}`\n"
                        f"- Exit code: `{rc}`\n\n"
                        f"```text\nPLAY RECAP\n{recap}\n```\n",
                    )
                else:
                    print("[ESCALATE] auto-heal limit reached, waiting for a human")
                    if not open_incident["escalated_reported"]:
                        open_incident["escalated_reported"] = True
                        append_report(
                            report_path,
                            f"### Escalation ({ts})\n"
                            f"Still drifting after {max_heal_attempts} remediation attempts. Manual intervention required.\n",
                        )
                previously_drifted_keys = {
                    (d["device"], d["code"], d["item"]) for d in drifted_details
                }
            else:
                if open_incident is not None and not any_unreachable:
                    ttr_sec = int(round((now_dt - open_incident["start_dt"]).total_seconds()))
                    att_used = open_incident["attempts"]
                    inc_id = open_incident["id"]
                    print(f"[RECOVERED] incident #{inc_id} closed, time to recover {ttr_sec}s")
                    append_report(
                        report_path,
                        f"### Verified recovered ({ts})\n"
                        f"Time to recover: {ttr_sec} s after {att_used} attempt(s).\n",
                    )
                    open_incident = None
                previously_drifted_keys = set()

            elapsed = time.monotonic() - t0
            print(f"polled {len(devices)} devices in {elapsed:.1f}s")


            remain = poll_interval - elapsed
            if remain > 0:
                time.sleep(remain)
    except KeyboardInterrupt:
        print("\nStopped by user.")



if __name__ == "__main__":
    main()
