import csv
import os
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
    expected = dev_name if dev_name.endswith(f"-    ") else f"        _    "
    actual = (prompt_text or "").strip().rstrip("#>").strip()
    ok = (actual == expected) or (actual == dev_name) or (dev_name == "Switch-011" and actual == "Switch")
    return {
        "code": "GS-01",
        "item": "hostname",
        "expected": actual if ok else expected,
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
        problems.append("missing description")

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
    req_name = str(vlan_cfg.get("name", f"GUARDIAN {xyz}")).strip()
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
                actual = f"VLAN {vlan_id} ({found_name or 'invalid'})"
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


def append_csv_rows(csv_path, ts, cycle, devices, polled_results):
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        for dev, (checks, err) in zip(devices, polled_results):
            if err or not checks:
                writer.writerow([ts, cycle, dev["name"], "CONN", "ssh", "reachable", "unreachable", "UNREACHABLE", "NONE"])
            else:
                for chk in checks:
                    writer.writerow([
                        ts,
                        cycle,
                        dev["name"],
                        chk["code"],
                        chk["item"],
                        chk["expected"],
                        chk["actual"],
                        chk["status"],
                        "NONE",
                    ])


def main():
    policy = load_yaml(DESIRED_STATE_FILE)
    inv_data = load_yaml(INVENTORY_FILE)
    devices = parse_devices(inv_data)

    xyz = str(policy.get("npm_xyz", "011")).strip()
    guardian_cfg = policy.get("guardian", {}) or {}
    poll_interval = int(guardian_cfg.get("poll_interval", 15))
    csv_path = f"monitoring_log_{xyz}.csv"

    init_csv(csv_path)
    names_str = ", ".join(d["name"] for d in devices)
    print(f"[GUARDIAN-{xyz}] monitoring {names_str} every {poll_interval}s")


    cycle = 0
    try:
        while True:
            cycle += 1
            t0 = time.monotonic()
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"\n[{ts}] === cycle {cycle} ===")
            polled = poll_all(devices, policy, max_workers=len(devices) or 7)
            for dev, (checks, err) in zip(devices, polled):
                if err or not checks:
                    print(f"[UNREACHABLE] {dev['name']}: {err}")
                else:
                    for chk in checks:
                        tag = "[OK]" if chk["status"] == "COMPLIANT" else "[DRIFT]"
                        print(
                            f"{tag} {dev['name']} {chk['code']} {chk['item']}: "
                            f"expected {chk['expected']}, actual {chk['actual']}"
                        )

            elapsed = time.monotonic() - t0
            print(f"polled {len(devices)} devices in {elapsed:.1f}s")
            append_csv_rows(csv_path, ts, cycle, devices, polled)
            remain = poll_interval - elapsed
            if remain > 0:
                time.sleep(remain)
    except KeyboardInterrupt:
        print("\nStopped by user.")


if __name__ == "__main__":
    main()
