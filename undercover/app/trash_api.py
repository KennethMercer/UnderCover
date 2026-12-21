"""The trash, on the server (core/trash.py; the maintainers' notes, Remote, the trash): what a delete asked from afar
left behind, and bringing it back.

    GET  /api/trash            what is in it: {items: [{id, kind, label, at, who, state, files, size}], size}
                               (the PC; the owner from afar)
    POST /api/trash/restore    {id}: put one thing back where it was (the PC; the owner from afar).
                               {all: true}: everything that is whole (PC only) -> {restored, failed}
    POST /api/trash/empty      {ids}: remove for good; no ids: everything that is whole (PC only, never from afar)

Nothing here empties by itself, and nothing empties from afar.
"""
from ..core import trash
from ..core.doctor import log as doctor_log
from ..core.voices import ModelError
from . import remote_api


def setup():
    """At startup: the kinds are known (their modules register), a take that was cut short is settled without
    deleting anything, and every trip to the trash is said on the PC."""
    from ..core import themes   # noqa: F401 - (each registers its kind in trash.KINDS)
    from ..doubleagent import project   # noqa: F401
    from ..frontman import history, songs   # noqa: F401
    from ..speakeasy import speak   # noqa: F401
    if _taken not in trash.HEARD:
        trash.HEARD.append(_taken)
    for item_id in trash.settle():
        doctor_log(f"The trash: a delete from afar that was cut short ({item_id}) was put back where it could be.")


WORDS = {"cover": "the cover", "speech": "the speech", "song": "the song", "theme": "the theme", "project": "the training project"}


def _taken(item: dict, who: dict | None):
    if who is not None:
        remote_api.announce({"label": who["label"], "name": who["device"]},
                            f"deleted {WORDS.get(item['kind'], 'a thing')} “{item['label']}”: it is in the trash, Restore brings it back")


def state() -> dict:
    items = trash.items()
    return {"items": items, "size": sum(i["size"] for i in items)}


def handle(h, method: str, p: str) -> bool:
    if p != "/api/trash" and not p.startswith("/api/trash/"):
        return False
    afar = getattr(h, "afar", None)   # None: asked at the PC
    if p == "/api/trash" and method == "GET":
        h._json(state())
        return True
    if method != "POST" or p not in ("/api/trash/restore", "/api/trash/empty"):
        raise LookupError("Not found")
    b = h._body()
    if p == "/api/trash/empty":
        if afar is not None:   # (the gate refuses it first: this is the route's own word)
            h._error("The trash is emptied at the PC.", 403)
            return True
        ids = b.get("ids")
        got = trash.empty([i for i in ids if isinstance(i, str)] if isinstance(ids, list) else None)
        doctor_log(f"The trash: {len(got['removed'])} item{'s' if len(got['removed']) != 1 else ''} removed for good at the PC.")
        h._json({**state(), **got})
        return True
    if b.get("all"):
        if afar is not None:
            h._error("Restore all is done at the PC. From afar, restore one thing at a time.", 403)
            return True
        restored, failed = [], []
        for item in trash.items():
            if item["state"] == "unreadable":
                continue
            try:
                restored.append(trash.restore(item["id"])["label"])
            except (ModelError, LookupError, OSError) as e:
                failed.append({"label": item["label"], "why": str(e)})
        doctor_log(f"The trash: {len(restored)} restored at the PC, {len(failed)} couldn't be.")
        h._json({**state(), "restored": restored, "failed": failed})
        return True
    try:
        got = trash.restore(b.get("id") if isinstance(b.get("id"), str) else "")
    except ModelError as e:   # something is in the way, or the item can't be trusted: nothing changed, and it says why
        h._error(str(e), 409)
        return True
    doctor_log(f"The trash: {got['label']} restored {'from afar' if afar is not None else 'at the PC'}.")   # (from afar the gate said it on the PC already)
    h._json({**state(), "restored": [got["label"]]})
    return True
