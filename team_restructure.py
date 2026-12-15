#!/usr/bin/env python3
"""
CF1 HubSpot origination team restructure (state teams -> role teams).

    python team_restructure.py                    # dry run: saves a snapshot, prints the plan
    python team_restructure.py --apply            # renames, nesting, moves
    python team_restructure.py --restore team_snapshot_XXXX.json --apply    # undo

Setup: pip install requests python-dotenv, with HUBSPOT_OWNER_USER_KEY in your .env
(needs settings.users.teams.read + settings.users.teams.write).

It only touches the teams in TEAMS and STATE_TEAMS and the people in MEMBERS.
Anyone else on those teams is reported and left alone.
People move one at a time: old memberships come off first, then the new one goes on.
Safe to re-run: every run plans from what HubSpot looks like right now.
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

import requests

try:  # reads a .env file if python-dotenv is installed
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BASE = "https://api.hubapi.com/settings/teams/2026-09"
TOKEN = os.environ.get("HUBSPOT_OWNER_USER_KEY") or os.environ.get("HUBSPOT_TOKEN", "")
KEEP = "KEEP"  # leave this team's parent exactly as it is today

# ----------------------------------------------------------------- CONFIG
# HubSpot team IDs. IDs never change, so the renames can't break the script.
ORIGINATION = "32493611"
SALES_MGR = "57721580"   # Arizona Manager today
SALES = "1200295"        # Arizona today
SALES_RR = "98719864"
LOA = "81467490"         # Arizona Assistant today
OA_MGR = "37779616"      # Arizona Cold Caller today
OA = "64497086"          # Inbound Team today
SALES_OPS = "60655907"

# old = name in HubSpot today, new = final name, parent = team it sits under
TEAMS = {
    ORIGINATION: {"old": "Origination", "new": "Origination", "parent": KEEP},
    SALES_MGR: {"old": "Arizona Manager", "new": "Sales Manager", "parent": ORIGINATION},
    SALES_OPS: {"old": "Sales Ops", "new": "Sales Ops", "parent": ORIGINATION},
    SALES: {"old": "Arizona", "new": "Sales", "parent": SALES_MGR},
    SALES_RR: {"old": "Sales RR", "new": "Sales RR", "parent": SALES},
    LOA: {"old": "Arizona Assistant", "new": "Loan Origination Assistant", "parent": SALES},
    OA_MGR: {"old": "Arizona Cold Caller", "new": "OA Manager", "parent": SALES},
    OA: {"old": "Inbound Team", "new": "OA", "parent": OA_MGR},
}

# Final main team for each person. Keys are HubSpot User IDs (not owner IDs).
MEMBERS = {
    ORIGINATION: {"10095452": "Zach Fuhriman"},
    SALES_MGR: {"10997809": "Jakob Fuhriman"},
    SALES_OPS: {"65137802": "Mike Kerr"},
    SALES: {
        "28170397": "Luis Cota",
        "50861358": "Damian Acereto",
        "69693966": "Gabrial Carter",
        "27950268": "Ethan Bubel",
        "78441603": "Erik Aguirre",
        "74797925": "Edgar Castro",
        "80168981": "Terry Lawson",
        "97023259": "Alex Caamano",
        "90257861": "Matthew Nicoll",
        "80719570": "Darren Taylor",
        "81909988": "Ty'Ell Thompson",
    },
    SALES_RR: {
        "26278122": "Alex Klassen",
        "81536414": "Zackary Weindorf",
        "89702949": "Bill Sullivan",
        "25798054": "Slaten Broyles",
        "86264278": "Hayden Hillman",
    },
    LOA: {
        "85587885": "Justin Phillips",
        "77902149": "Anthony Vigil",
        "54944594": "Tad Mattson",
        "82935445": "Lily Ritchey",
    },
    OA_MGR: {"60727379": "Nemanja Dragojevic"},
    OA: {
        "80081675": "Ricardo Garcia",
        "91260830": "Nathan Bass",
        "93605199": "Alan Aguero",
        "91931840": "Collin Campbell",
        "94091044": "Diego Perez",
    },
}

# State teams the roster moves out of. Left in place, to deprecate by hand afterwards.
STATE_TEAMS = {
    "991546": "Colorado",
    "2864598": "Texas",
    "33029960": "Tennessee",
    "81844989": "North Carolina",
    "41896329": "Georgia",
    "37779624": "Colorado Assistant",
    "37779655": "Texas Assistant",
    "64120510": "Georgia Assistant",
    "72552084": "Tennessee Assistant",
    "81467529": "Texas Cold Caller",
}

ROSTER = {uid: name for people in MEMBERS.values() for uid, name in people.items()}
LABEL = {"DEFAULT": "main", "EXTRA": "extra"}


# -------------------------------------------------------------------- API
class ApiError(Exception):
    def __init__(self, status, text, method, path):
        super().__init__(f"{method} {path} -> {status}: {text[:400]}")
        self.status = status


def api(method, path="", **kw):
    """One HubSpot call. Retries when rate limited, raises ApiError on any failure."""
    headers = {"Authorization": f"Bearer {TOKEN}"}
    for attempt in range(5):
        r = requests.request(method, BASE + path, headers=headers, timeout=30, **kw)
        if r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", 2)) + attempt)
            continue
        if not r.ok:
            raise ApiError(r.status_code, r.text, method, path)
        time.sleep(0.12)
        return r.json() if r.content else None
    raise ApiError(429, "still rate limited after 5 tries", method, path)


def read_members(tid):
    members, after = {}, None
    while True:
        params = {"limit": 100}
        if after:
            params["after"] = after
        page = api("GET", f"/{tid}/members", params=params) or {}
        for m in page.get("results", []):
            uid, typ = str(m["userId"]), m.get("type", "DEFAULT")
            if members.get(uid) != "DEFAULT":
                members[uid] = typ
        after = ((page.get("paging") or {}).get("next") or {}).get("after")
        if not after:
            return members


def read_state(team_ids):
    """{team_id: {"name", "parent", "members": {user_id: "DEFAULT" | "EXTRA"}}}"""
    state = {}
    for tid in team_ids:
        team = api("GET", f"/{tid}")
        parent = team.get("parentTeamId")
        parent = str(parent) if parent not in (None, "", 0, "0") else None
        state[tid] = {"name": team["name"], "parent": parent, "members": read_members(tid)}
    return state


def add_member(tid, uid, typ):
    api("POST", f"/{tid}/members", json={"userId": uid, "type": typ})


def remove_member(tid, uid, typ):
    try:
        api("DELETE", f"/{tid}/members/{uid}", params={"type": "EXTRA"} if typ == "EXTRA" else None)
    except ApiError as e:
        if e.status != 404:  # 404 = already gone, which is what we wanted
            raise


# ------------------------------------------------------------ TARGET + PLAN
def check_config(current):
    """Stop before any change if a team ID points at the wrong team."""
    problems = []
    for tid, cfg in TEAMS.items():
        if current[tid]["name"].strip() not in (cfg["old"], cfg["new"]):
            problems.append(f"Team {tid} is named '{current[tid]['name']}', expected '{cfg['old']}' or '{cfg['new']}'")
    for tid, name in STATE_TEAMS.items():
        if current[tid]["name"].strip() != name:
            problems.append(f"Team {tid} is named '{current[tid]['name']}', expected '{name}'")
    if sum(len(people) for people in MEMBERS.values()) != len(ROSTER):
        problems.append("Someone is listed under two teams in MEMBERS")
    if problems:
        sys.exit("CONFIG PROBLEM, nothing changed:\n  " + "\n  ".join(problems))
    on_a_team = {uid for team in current.values() for uid in team["members"]}
    for uid, name in ROSTER.items():
        if uid not in on_a_team:
            print(f"  WARNING: {name} ({uid}) is not on any of these teams today. Check the User ID.")


def restructure_target(current):
    target = {}
    for tid, cfg in TEAMS.items():
        parent = current[tid]["parent"] if cfg["parent"] == KEEP else cfg["parent"]
        target[tid] = {"name": cfg["new"], "parent": parent, "members": {uid: "DEFAULT" for uid in MEMBERS[tid]}}
    for tid in STATE_TEAMS:  # same name, same parent, just emptied of roster people
        target[tid] = {"name": current[tid]["name"], "parent": current[tid]["parent"], "members": {}}
    return target


def depth(state, tid, seen=()):
    parent = state[tid]["parent"]
    if not parent or parent not in state or parent in seen:
        return 0
    return 1 + depth(state, parent, seen + (tid,))


def make_plan(current, target):
    """What it takes to turn `current` into `target`. Only roster people are ever moved."""
    plan = {"rename": [], "nest": [], "remove": [], "add": []}
    for tid, want in target.items():
        have = current[tid]
        if have["name"] != want["name"]:
            plan["rename"].append((tid, have["name"], want["name"]))
        if have["parent"] != want["parent"]:
            plan["nest"].append((tid, have["parent"], want["parent"]))
        for uid, typ in have["members"].items():
            if uid in ROSTER and want["members"].get(uid) != typ:
                plan["remove"].append((tid, uid, typ))
        for uid, typ in want["members"].items():
            if uid in ROSTER and have["members"].get(uid) != typ:
                plan["add"].append((tid, uid, typ))
    # Parents before children. Arizona Manager sits under Arizona today and that flips,
    # so the order matters or HubSpot would see a loop.
    plan["nest"].sort(key=lambda step: depth(target, step[0]))
    return plan


def print_plan(plan, current, target):
    tname = lambda tid: target[tid]["name"].strip() if tid in target else f"team {tid}"
    for tid, old, new in plan["rename"]:
        print(f"  RENAME   {old.strip()}  ->  {new.strip()}")
    for tid, old, new in plan["nest"]:
        print(f"  NEST     {tname(tid)}  under  {tname(new) if new else '(top level)'}")
    for tid, uid, typ in plan["remove"]:
        print(f"  REMOVE   {ROSTER[uid]}  from  {current[tid]['name'].strip()} ({LABEL[typ]})")
    for tid, uid, typ in plan["add"]:
        print(f"  ADD      {ROSTER[uid]}  ->  {tname(tid)} as {LABEL[typ]}")
    for team in current.values():
        for uid in team["members"]:
            if uid not in ROSTER:
                print(f"  NOTE     user {uid} is on {team['name'].strip()} but not on the roster. Left alone.")
    counts = ", ".join(f"{len(steps)} {phase}" for phase, steps in plan.items() if steps)
    print(f"\n  Total: {counts or 'nothing to do, HubSpot already matches'}")


# ------------------------------------------------------------------ APPLY
def move_person(uid, current, target):
    """Removes first, adds second. Each add checks HubSpot live, in case a remove took too much."""
    for tid, team in current.items():
        have = team["members"].get(uid)
        if have and target[tid]["members"].get(uid) != have:
            print(f"  removing {ROSTER[uid]} from {team['name'].strip()} ({LABEL[have]})")
            remove_member(tid, uid, have)
    wants = [(tid, team["members"][uid]) for tid, team in target.items() if uid in team["members"]]
    for tid, typ in sorted(wants, key=lambda w: w[1] != "DEFAULT"):  # main team first
        if read_members(tid).get(uid) != typ:
            print(f"  adding {ROSTER[uid]} to {target[tid]['name'].strip()} as {LABEL[typ]}")
            add_member(tid, uid, typ)


def apply_plan(scope, target):
    current = read_state(scope)
    plan = make_plan(current, target)
    for tid, old, new in plan["rename"]:
        print(f"  renaming {old.strip()} -> {new.strip()}")
        api("PATCH", f"/{tid}", json={"name": new})
    for tid, old, new in plan["nest"]:
        parent = target[new]["name"].strip() if new in target else (new or "(top level)")
        print(f"  nesting {target[tid]['name'].strip()} under {parent}")
        api("PATCH", f"/{tid}", json={"parentTeamId": new})
    for uid in dict.fromkeys(step[1] for step in plan["remove"] + plan["add"]):
        move_person(uid, current, target)

    left = {phase: steps for phase, steps in make_plan(read_state(scope), target).items() if steps}
    if left:
        print("\nNOT FULLY DONE. Run it again. Still different from the target:")
        print(json.dumps(left, indent=2))
    else:
        print("\nVerified: HubSpot matches the target.")
    return not left


# ------------------------------------------------------------------- MAIN
def main(argv=None):
    p = argparse.ArgumentParser(description="CF1 origination team restructure")
    p.add_argument("--apply", action="store_true", help="actually change HubSpot (default is a dry run)")
    p.add_argument("--restore", metavar="SNAPSHOT.json", help="put teams back the way a snapshot file had them")
    args = p.parse_args(argv)
    if not TOKEN:
        sys.exit("No token found. Put HUBSPOT_OWNER_USER_KEY in your .env or environment first.")

    scope = list(TEAMS) + list(STATE_TEAMS)
    print(f"Reading {len(scope)} teams from HubSpot...")
    current = read_state(scope)

    stamp, n = f"team_snapshot_{datetime.now():%Y%m%d_%H%M%S}", 1
    backup = f"{stamp}.json"
    while os.path.exists(backup):  # never overwrite an earlier snapshot
        n += 1
        backup = f"{stamp}_{n}.json"
    with open(backup, "w") as f:
        json.dump({"taken_at": datetime.now().isoformat(), "teams": current}, f, indent=2)
    print(f"Snapshot saved to {backup}\n")

    if args.restore:
        with open(args.restore) as f:
            target = json.load(f)["teams"]
    else:
        check_config(current)
        target = restructure_target(current)

    plan = make_plan(current, target)
    print("PLAN (restore):" if args.restore else "PLAN:")
    print_plan(plan, current, target)

    if not args.apply:
        print("\nDry run. Nothing changed. Add --apply to make these changes.")
        return 0
    if not any(plan.values()):
        return 0
    if input("\nType yes to apply this to HubSpot: ").strip().lower() != "yes":
        print("Cancelled. Nothing changed.")
        return 0

    print("\nAPPLYING:")
    try:
        ok = apply_plan(scope, target)
    except ApiError as e:
        print(f"\nSTOPPED on an API error:\n  {e}")
        print(f"Earlier steps already went through. Re-run to continue, or undo with: --restore {backup} --apply")
        return 1
    print(f"To undo this run: python team_restructure.py --restore {backup} --apply")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())