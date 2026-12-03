#!/usr/bin/env python3
"""Report the shared org items one revoked member could access, with username, URIs and collection managers.

Public API (unencrypted): members, groups, collection assignments.
CLI (encrypted): item and collection names.
The two run in parallel.

Output CSV columns:
  Item Name, Username, URI(s)  the item (URIs joined with "; ")
  Managers                     active members with Manage on any of the item's collections the user had
  Collections                  the user's collections the item is in

Env:
  BW_CLIENT_ID, BW_CLIENT_SECRET  organization API key ("organization.xxxx")
  BW_ORG_ID                       organization id
    (all three: Admin Console > Settings > Organization info > View API key)
  BW_SESSION                      from `bw unlock --raw` (account that can see all org items)
  BW_API_URL, BW_IDENTITY_URL     optional, for EU / self-hosted (default: bitwarden.com)
    These only cover the Public API; also point the CLI there with `bw config server <url>`.

Setup:
  bw config server https://vault.bitwarden.eu   # only for EU / self-hosted, before login
  bw login
  export BW_SESSION=$(bw unlock --raw)
  export BW_CLIENT_ID=organization.xxxx BW_CLIENT_SECRET=xxxx BW_ORG_ID=xxxx

Usage:
  python3 revokedUsersAccessReport.py --user someone@company.com [out.csv]
  python3 revokedUsersAccessReport.py --self-test
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API = os.environ.get("BW_API_URL", "https://api.bitwarden.com")
IDENTITY = os.environ.get("BW_IDENTITY_URL", "https://identity.bitwarden.com")
REVOKED = -1
LOGIN = 1  # Bitwarden cipher type
FIELDS = ["Item Name", "Username", "URI(s)", "Managers", "Collections"]


def get_token():
    data = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "scope": "api.organization",
        "client_id": os.environ["BW_CLIENT_ID"],
        "client_secret": os.environ["BW_CLIENT_SECRET"],
    }).encode()
    with urllib.request.urlopen(f"{IDENTITY}/connect/token", data) as r:
        return json.load(r)["access_token"]


def api_get(token, path):
    req = urllib.request.Request(f"{API}/public{path}", headers={"Authorization": f"Bearer {token}"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 4:
                raise
            time.sleep(2 ** attempt)  # rate limited: back off and retry


def find_revoked_member(members, email):
    user = next((m for m in members if (m.get("email") or "").lower() == email.lower()), None)
    if user is None:
        sys.exit(f"no member with email {email}")
    if user["status"] != REVOKED:
        sys.exit(f"{email} is not a revoked member")
    return user


def user_collection_ids(user, groups):
    ids = {c["id"] for c in user.get("collections") or []}
    for gid in user.get("groupIds") or []:
        ids |= {c["id"] for c in (groups.get(gid) or {}).get("collections") or []}
    return ids


def fetch_api(email):
    token = get_token()
    with ThreadPoolExecutor(8) as ex:
        groups_f = ex.submit(api_get, token, "/groups")
        members = api_get(token, "/members")["data"]
        user = find_revoked_member(members, email)
        user_gids = ex.submit(api_get, token, f"/members/{user['id']}/group-ids")
        groups = {g["id"]: g for g in groups_f.result()["data"]}
        user["groupIds"] = user_gids.result()
        # Only groups that manage one of the user's collections can contribute managers.
        user_colls = user_collection_ids(user, groups)
        mgr_groups = [g for g in groups.values()
                      if any(c.get("manage") and c["id"] in user_colls for c in g.get("collections") or [])]
        for g, mids in zip(mgr_groups, ex.map(lambda g: api_get(token, f"/groups/{g['id']}/member-ids"), mgr_groups)):
            g["memberIds"] = mids
    return user, members, groups


def bw(*args):
    out = subprocess.run(["bw", *args], check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else None


def fetch_cli(org_id):
    # avoid reporting from a stale local cache; prints plain text, not JSON
    subprocess.run(["bw", "sync"], check=True, capture_output=True)
    with ThreadPoolExecutor(2) as ex:
        items = ex.submit(bw, "list", "items", "--organizationid", org_id)
        colls = ex.submit(bw, "list", "collections", "--organizationid", org_id)
        return items.result(), {c["id"]: c["name"] for c in colls.result()}


def build_rows(user, members, groups, items, coll_names):
    user_colls = user_collection_ids(user, groups)
    by_id = {m["id"]: m for m in members}
    managers = {}  # collection id -> emails of active members with Manage
    for m in members:
        for c in m.get("collections") or []:
            if c.get("manage") and c["id"] in user_colls and m["status"] != REVOKED:
                managers.setdefault(c["id"], set()).add(m["email"])
    for g in groups.values():
        managed = {c["id"] for c in g.get("collections") or [] if c.get("manage")} & user_colls
        for mid in g.get("memberIds") or []:
            m = by_id.get(mid)
            if m and m["status"] != REVOKED:
                for cid in managed:
                    managers.setdefault(cid, set()).add(m["email"])

    rows = []
    for it in items:
        cids = [c for c in it.get("collectionIds") or [] if c in user_colls]
        if it.get("type") != LOGIN or not cids:
            continue
        login = it.get("login") or {}
        rows.append({
            "Item Name": it.get("name") or "",
            "Username": login.get("username") or "",
            "URI(s)": "; ".join(u["uri"] for u in login.get("uris") or [] if u.get("uri")),
            "Managers": "; ".join(sorted(set().union(*(managers.get(c, set()) for c in cids)))),
            "Collections": "; ".join(sorted(coll_names.get(c, c) for c in cids)),
        })
    return sorted(rows, key=lambda r: r["Item Name"].lower())


def self_test():
    members = [
        {"id": "r1", "email": "Gone@x.com", "status": REVOKED, "collections": [{"id": "c1"}]},
        {"id": "r2", "email": "gone2@x.com", "status": REVOKED, "collections": []},
        {"id": "m1", "email": "boss@x.com", "status": 2, "collections": [{"id": "c1", "manage": True}]},
        {"id": "m2", "email": "lead@x.com", "status": 2, "collections": []},
        {"id": "m3", "email": "other@x.com", "status": 2, "collections": [{"id": "c3", "manage": True}]},
    ]
    groups = {
        "g1": {"id": "g1", "name": "Eng", "memberIds": ["m2", "r2"], "collections": [{"id": "c2", "manage": True}]},
        "g2": {"id": "g2", "name": "Ops", "collections": [{"id": "c2"}]},
    }
    items = [
        {"id": "i1", "name": "DB", "type": LOGIN, "collectionIds": ["c1", "c2", "c3"],
         "login": {"username": "root", "uris": [{"uri": "db.local"}, {"uri": "db2.local"}]}},
        {"id": "i2", "name": "Card", "type": LOGIN, "collectionIds": ["c3"]},
        {"id": "i3", "name": "Note", "type": 2, "collectionIds": ["c1"]},  # not a login, so excluded
    ]
    user = find_revoked_member(members, "gone@X.com")
    user["groupIds"] = ["g2"]
    rows = build_rows(user, members, groups, items, {"c1": "Shared", "c2": "Infra", "c3": "Finance"})
    assert rows == [{
        "Item Name": "DB", "Username": "root", "URI(s)": "db.local; db2.local",
        # c3 (Finance) is not the user's, so neither it nor its manager other@x.com appears;
        # r2 is in a managing group but revoked, so not a manager
        "Managers": "boss@x.com; lead@x.com",
        "Collections": "Infra; Shared",
    }], rows
    for bad in ("boss@x.com", "nobody@x.com"):
        try:
            find_revoked_member(members, bad)
            raise AssertionError(bad)
        except SystemExit:
            pass
    print("self-test ok")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--user", help="email of the revoked member to report on")
    p.add_argument("--self-test", action="store_true")
    p.add_argument("out", nargs="?", help="output CSV (default: revoked_<email>_access_report.csv)")
    args = p.parse_args()
    if args.self_test:
        return self_test()
    if not args.user:
        p.error("--user is required")
    for var in ("BW_CLIENT_ID", "BW_CLIENT_SECRET", "BW_ORG_ID", "BW_SESSION"):
        if not os.environ.get(var):
            sys.exit(f"missing env var {var}")
    out = args.out or f"revoked_{args.user}_access_report.csv"

    with ThreadPoolExecutor(2) as ex:
        api_f = ex.submit(fetch_api, args.user)
        cli_f = ex.submit(fetch_cli, os.environ["BW_ORG_ID"])
        user, members, groups = api_f.result()
        items, coll_names = cli_f.result()

    rows = build_rows(user, members, groups, items, coll_names)
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)

    print(f"{user['email']}: {len(rows)} items -> {out}", file=sys.stderr)
    if user.get("type") in (0, 1):
        print("note: this user was an owner/admin and may also have had org-wide access not shown here",
              file=sys.stderr)


if __name__ == "__main__":
    main()
