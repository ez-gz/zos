"""Provider disclosures on the server-rendered tools matrix."""

import re

import pytest

from zos.web.admin_views import render_policy_page


def render(**options):
    clients = [
        {"id": str(i), "name": f"Test client {i}", "kind": "bearer", "trust_ceiling": "owner"}
        for i in range(3)
    ]
    tools = []
    for provider, name, tier, online in (
        ("desk", "desk_run", "external", False),
        ("notes", "notes_read", "read", True),
        ("docs", "docs_fetch", "read", True),
        ("notes", "notes_edit", "write", True),
        ("notes", "notes_list", "read", False),
    ):
        tools.append(
            {
                "provider": provider,
                "name": name,
                "online": online,
                "tier": tier,
                "read_only_hint": tier == "read",
                "destructive_hint": False,
                "open_world_hint": False,
                "global_override": "allow" if name == "notes_read" else None,
                "per_client": [
                    {
                        "client_id": c["id"],
                        "effective": "deny",
                        "explicit": "deny"
                        if name.startswith("notes_") and name != "notes_list" and c["id"] == "2"
                        else None,
                    }
                    for c in clients
                ],
            }
        )
    return render_policy_page(
        matrix={"tools": tools, "clients": clients, "custom_rules": []},
        csrf_token="fixture",
        provider_kinds={"desk": "device", "notes": "module", "docs": "connector"},
        **options,
    )


def test_groups_counts_and_order():
    html = render()
    groups = re.findall(
        r'<details id="provider-([^"]+)"[^>]*><summary>(.*?)</summary>(.*?)</details>', html, re.S
    )
    assert [g[0] for g in groups] == ["docs", "notes", "desk"]
    assert "connector" in groups[0][1] and "1 tool" in groups[0][1]
    assert "offline" not in groups[1][1] and "module" in groups[1][1]
    assert all(label in groups[1][1] for label in ("3 tools", "2 read · 1 write", "2 overrides"))
    assert "offline" in groups[2][1] and "1 external" in groups[2][1] and "device" in groups[2][1]
    assert re.findall(r"<code>([^<]*)</code>", groups[1][2]) == [
        "notes_read",
        "notes_edit",
        "notes_list",
    ]
    assert len(set(re.findall(r"(<colgroup>.*?</thead>)", html))) == 1
    assert "/admin/policy?open=all" in html and "/admin/policy?open=none" in html


@pytest.mark.parametrize(
    ("options", "opened"),
    [
        ({}, ["notes"]),
        ({"open_groups": "all"}, ["docs", "notes", "desk"]),
        ({"open_groups": "none"}, []),
        ({"open_groups": "desk"}, ["notes", "desk"]),
        ({"posted_tool": "docs_fetch"}, ["docs", "notes"]),
    ],
)
def test_open_groups(options, opened):
    html = render(**options)
    assert (
        re.findall(r'<details id="provider-([^"]+)" class="policy-provider" open>', html) == opened
    )
    if "posted_tool" in options:
        assert 'href="#provider-docs"' in html


def test_each_tool_keeps_tier_global_and_client_forms():
    for row in re.findall(r'<tr class="(?:offline)?">(.*?)</tr>', render(), re.S):
        name = re.search(r"<code>([^<]+)</code>", row)[1]
        forms = re.findall(
            r'<form class="seg-form" method="post" action="([^"]+)">(.*?)</form>', row, re.S
        )
        assert [action for action, _ in forms] == [
            "/admin/policy/tier",
            *(["/admin/policy/set"] * 4),
        ]
        for index, (_, form) in enumerate(forms):
            assert (
                f'name="pattern" value="{name}"' in form
                and 'name="csrf_token" value="fixture"' in form
            )
            if index >= 2:
                assert f'name="client_id" value="{index - 2}"' in form
            else:
                assert 'name="client_id"' not in form
            choices = re.findall(
                r'<button type="submit" name="(?:tier|decision)" value="([^"]+)"', form
            )
            assert choices == (
                ["read", "write", "external"]
                if index == 0
                else ["allow", "require_approval", "deny"]
            )
            override = (name == "notes_read" and index in (1, 4)) or (
                name == "notes_edit" and index == 4
            )
            assert ('formaction="/admin/policy/clear"' in form) == override
