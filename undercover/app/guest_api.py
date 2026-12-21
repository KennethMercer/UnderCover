"""A guest's files (sharing; nothing asks yet: the gate does, in its own part). The index core/guest.py describes,
made from the three stores a guest's things live in."""
from ..core import guest
from ..frontman import history, songs
from ..speakeasy import speak


def files(mark) -> frozenset:
    """The files of the guest with this mark, as they are now: their covers' audio, their speech, the songs they hold."""
    return guest.index([*history.files_for(mark), *speak.files_for(mark), *songs.files_for(mark)])


def may_file(mark, resolved) -> bool:
    """Whether the file a request would open (its real path, resolved by the caller) is this guest's."""
    return guest.names(files(mark), resolved)
