"""Private admin catalog. Only the selected entry moves to the recycle bin."""

import hashlib
import json
import secrets


def key():
    return secrets.token_hex(10)


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def revision(st):
    return (st.get("contest_id"), st.get("catalog_revision"))


def tag_variants(st):
    # Older versions saved a single shared title. Do not infer earlier titles or groups.
    group = st.get("contest_id") or key()
    for v in st["variants"]:
        v.setdefault("event_id", group)
        v.setdefault("event_title", st["title"])
        v.setdefault("event_subtitle", st["subtitle"])
        v.setdefault("variant_id", key())


def choices(st, area):
    """Keep indices server-side, tied to a specific revision of the catalog."""
    result = []
    if area in ("active", "finish"):
        groups = {}
        for i, v in enumerate(st["variants"]):
            groups.setdefault(v.get("event_id"), []).append(i)
        for indices in groups.values():
            first = st["variants"][indices[0]]
            title = first.get("event_title", st["title"])
            if len(indices) > 1:
                result.append((f"Весь конкурс · {title}", indices))
                if area == "finish":
                    continue
            for i in indices:
                v = st["variants"][i]
                scope = "Только" if len(indices) > 1 else title[:20]
                result.append((f"{i + 1}. {scope} «{v['name']}» · № {v['from_n']}–{v['to_n']}", [i]))
    else:
        rows = st.get("past_contests" if area == "archive" else "removed_contests", [])
        for i in reversed(range(len(rows))):
            row = rows[i]
            entry = row if area == "archive" else row["entry"]
            date = (row.get("removed_at") or row.get("closed_at") or "")[:10]
            title = entry["title"][:26]
            if len(entry["variants"]) == 1:
                title += " · " + entry["variants"][0]["name"]
            result.append((f"{i + 1}. {date} · {title}", [i]))
    return result


def rejected_rows(rows, mapping):
    return [dict(row, variant=mapping[row["variant"]]) for row in rows if row["variant"] in mapping]


def entry_for(st, area, indices):
    if area == "archive":
        return st["past_contests"][indices[0]]
    if area == "bin":
        return st["removed_contests"][indices[0]]["entry"]
    selected = [st["variants"][i] for i in indices]
    first = selected[0]
    return {
        "title": first.get("event_title", st["title"]),
        "subtitle": first.get("event_subtitle", st["subtitle"]),
        "variants": selected,
        "contest_id": st.get("contest_id"),
        "rejected": rejected_rows(st.get("rejected", []), {i: j for j, i in enumerate(indices)}),
    }


def layout(st):
    # Other people may reserve tickets in the meantime. Only compare variant identities.
    return [v.get("variant_id") for v in st["variants"]]


def restore_active(st, removed):
    return removed["area"] == "active" and removed["remaining"] == layout(st)


def reindex(st, variants, mapping):
    """Retain references for surviving variants. An old selection must never switch prices."""
    st["variants"] = variants
    st["finished"] = False
    st["rejected"] = rejected_rows(st.get("rejected", []), mapping)
    for selection in st["selections"].values():
        selection["vi"] = mapping.get(selection["vi"], -1)
    active = {r["order_id"] for v in variants for r in v["reserved"].values()}
    for uid, upload in list(st["uploads"].items()):
        upload["ids"] = [oid for oid in upload["ids"] if oid in active]
        if not upload["ids"]:
            del st["uploads"][uid]
    last = variants[-1] if variants else {}
    st.update(title=last.get("event_title", ""), subtitle=last.get("event_subtitle", ""),
              contest_id=key(), indices_changed=True)
    for name in ("sbp_phone", "sbp_name", "sbp_comment"):
        st[name] = last.get("pay", {}).get(name, "")


def move_out(st, area, indices, admin_id, stamp):
    if area == "archive":
        entry = st["past_contests"].pop(indices[0])
    else:
        tag_variants(st)
        entry = entry_for(st, area, indices)
        entry["closed_at"] = stamp
        selected = set(indices)
        keep = [i for i in range(len(st["variants"])) if i not in selected]
        reindex(st, [st["variants"][i] for i in keep], {i: j for j, i in enumerate(keep)})
    if area == "finish":
        entry["closed_by"] = admin_id
        st.setdefault("past_contests", []).append(entry)
        st["finished"] = not st["variants"]
        return
    st.setdefault("removed_contests", []).append({
        "entry": entry, "area": area, "positions": indices, "remaining": layout(st),
        "removed_at": stamp, "removed_by": admin_id,
    })


def put_back(st, index):
    removed = st["removed_contests"].pop(index)
    entry = removed["entry"]
    slots = removed["positions"]
    if not restore_active(st, removed):
        archive = st.setdefault("past_contests", [])
        archive.insert(slots[0] if removed["area"] == "archive" else len(archive), entry)
        return "Восстановлено в архиве."
    variants = list(st["variants"])
    for i, v in zip(slots, entry["variants"]):
        variants.insert(i, v)
    restored = set(slots)
    keep = [i for i in range(len(variants)) if i not in restored]
    reindex(st, variants, dict(enumerate(keep)))
    st["rejected"].extend(rejected_rows(entry.get("rejected", []), dict(enumerate(slots))))
    return "Восстановлено в текущем конкурсе."


def commit(st, plan, uid, at, phase):
    """Validate the exact preview under the same Store lock that saves the change."""
    if tuple(plan["revision"]) != revision(st) or uid != plan["admin"]:
        return None
    area, indices = plan["area"], plan["indices"]
    if area not in ("active", "archive", "bin", "finish") or not any(
        indices == ids for _, ids in choices(st, area)
    ):
        return None
    entry = entry_for(st, area, indices)
    if area == "finish" and phase(entry) != "ready":
        return None
    if digest(entry) != plan["snapshot"]:
        return None
    if area == "bin":
        result = put_back(st, indices[0])
    else:
        move_out(st, area, indices, uid, at)
        if area == "finish":
            result = "🏁 Конкурс завершён. Участники и проверенные чеки доступны в разделе «Архив»."
        else:
            result = "Удалено. Вернуть можно через «Удалить конкурс» → «Корзина»."
    st["catalog_revision"] = key()
    return result
