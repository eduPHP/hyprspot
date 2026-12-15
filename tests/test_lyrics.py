"""Letras: LRC, escolha da versão no LRCLIB, cache, cliente e a aba Letra."""
import json
import os
import urllib.parse

import pytest

from hyprspot.lyrics import (MISS_TTL_S, NONE, Lyrics, LyricsCache, LyricsClient, clean_title, current_index,
                             from_record, get_url, parse_lrc, pick, plain_lines, primary_artist, search_url)
from hyprspot.model import Track

T = Track("spotify:track:abc", "Highway Star - Remastered 2012", "Deep Purple", "Machine Head", 365_000)


def test_parse_lrc_reads_times_and_skips_tags():
    lrc = "[ar: Deep Purple]\n[00:01.50] Nobody gonna take my car\n[00:05.2]I'm gonna race it to the ground\n" \
          "[01:02.345][00:09.00]Nobody gonna beat my car\n[00:12.00] \n[00:13.00]\n[00:14.00] Back"
    assert parse_lrc(lrc) == (
        (1500, "Nobody gonna take my car"), (5200, "I'm gonna race it to the ground"),
        (9000, "Nobody gonna beat my car"), (12000, ""), (14000, "Back"), (62345, "Nobody gonna beat my car"))


def test_parse_lrc_applies_offset_and_handles_empty():
    assert parse_lrc("[offset:+500]\n[00:02.00]oi") == ((1500, "oi"),)
    assert parse_lrc(None) == () and parse_lrc("só texto") == ()


def test_plain_lines_keeps_one_blank_between_stanzas():
    assert plain_lines("\n a \n\n\n b \nc\n") == ("a", "", "b", "c")


def test_from_record_prefers_synced_then_plain_and_marks_instrumental():
    rec = {"syncedLyrics": "[00:01.00]um\n[00:02.00]dois", "plainLyrics": "um\ndois"}
    assert from_record(rec).lines == ((1000, "um"), (2000, "dois"))
    assert from_record(rec, synced_ok=False) == Lyrics(plain=("um", "dois"))
    assert from_record({"syncedLyrics": "[00:01.00]só", "plainLyrics": None}, synced_ok=False).plain == ("só",)
    assert from_record({"instrumental": True}).instrumental
    assert from_record({"plainLyrics": "", "syncedLyrics": None}) == NONE
    assert not from_record(None).found


def test_clean_title_and_primary_artist():
    assert clean_title("Highway Star - Remastered 2012") == "Highway Star"
    assert clean_title("Song (feat. Someone)") == "Song"
    assert clean_title("Garota de Ipanema - Ao Vivo") == "Garota de Ipanema"
    assert clean_title("Hey - You") == "Hey - You"  # hífen que faz parte do nome fica
    assert primary_artist("Anitta, Cardi B") == "Anitta"


def test_urls_use_the_exact_track_then_the_clean_name():
    q = urllib.parse.parse_qs(urllib.parse.urlparse(get_url(T)).query)
    assert q == {"track_name": [T.title], "artist_name": ["Deep Purple"], "album_name": ["Machine Head"],
                 "duration": ["365"]}
    assert get_url(Track("u", "x", "y")) is None  # sem duração o /get não acha nada
    q = urllib.parse.parse_qs(urllib.parse.urlparse(search_url(T)).query)
    assert q == {"track_name": ["Highway Star"], "artist_name": ["Deep Purple"]}


def rec(name="Highway Star", artist="Deep Purple", dur=365, synced=True, plain=True, instrumental=False):
    return {"trackName": name, "artistName": artist, "duration": dur, "instrumental": instrumental,
            "syncedLyrics": f"[00:01.00]{name} {dur}" if synced else None,
            "plainLyrics": f"{name} {dur}" if plain else None}


def test_pick_prefers_synced_with_matching_duration():
    got = pick([rec(dur=380), rec(dur=366, synced=False), rec(dur=364)], T)
    assert got.lines == ((1000, "Highway Star 364"),)


def test_pick_drops_sync_when_only_another_version_matches():
    got = pick([rec(dur=400), rec(name="Smoke on the Water", dur=365)], T)
    assert got == Lyrics(plain=("Highway Star 400",))


def test_pick_ignores_other_songs_and_far_durations():
    assert pick([rec(artist="Outra Banda"), rec(dur=600), rec(name="Highway Star (Live)", dur=999)], T) == NONE
    assert pick([], T) == NONE and pick(None, T) == NONE


def test_current_index():
    lines = ((1000, "a"), (2000, "b"), (3000, "c"))
    assert [current_index(lines, p) for p in (0, 999, 1000, 2500, 9999)] == [-1, -1, 0, 1, 2]
    assert current_index((), 5000) == -1


def test_cache_round_trip_and_miss_expiry(tmp_path):
    c = LyricsCache(tmp_path)
    assert c.get("u") is None
    lyr = Lyrics(lines=((1000, "olá"),))
    c.put("u", lyr, now=100)
    assert c.get("u", now=100) == lyr
    c.put("miss", NONE, now=100)
    assert c.get("miss", now=100 + MISS_TTL_S - 1) == NONE  # já sabemos que não tem
    assert c.get("miss", now=100 + MISS_TTL_S + 1) is None  # passou o prazo: busca de novo


def test_cache_evicts_the_oldest(tmp_path):
    c = LyricsCache(tmp_path, max_files=2)
    for i in range(4):
        c.put(f"u{i}", NONE)
        os.utime(c.path_for(f"u{i}"), (i, i))
    c.evict()
    assert sorted(p.name for p in tmp_path.glob("*.json")) == sorted(c.path_for(u).name for u in ("u2", "u3"))


class FakeTransport:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, method, url, headers, body, cb):
        self.calls.append((url, headers))
        status, data, error = self.replies.pop(0)
        cb(status, {}, json.dumps(data).encode() if data is not None else b"", error)


def fetch(client, track=T):
    out = []
    client.fetch(track, lambda lyr, err: out.append((lyr, err)))
    return out[0]


def test_client_uses_exact_match_and_caches(tmp_path):
    tr = FakeTransport([(200, rec(dur=365), None)])
    client = LyricsClient(tr, LyricsCache(tmp_path))
    lyr, err = fetch(client)
    assert err is None and lyr.synced
    assert "/api/get?" in tr.calls[0][0] and tr.calls[0][1]["User-Agent"].startswith("hyprspot/")
    assert fetch(client) == (lyr, None) and len(tr.calls) == 1  # segunda vez vem do disco


def test_client_falls_back_to_search_and_remembers_misses(tmp_path):
    tr = FakeTransport([(404, {"message": "not found"}, None), (200, [rec(dur=363)], None)])
    lyr, err = fetch(LyricsClient(tr, LyricsCache(tmp_path)))
    assert lyr.lines and "/api/search?" in tr.calls[1][0]
    tr = FakeTransport([(404, None, None), (200, [], None)])
    client = LyricsClient(tr, LyricsCache(tmp_path / "b"))
    assert fetch(client) == (NONE, None)
    assert fetch(client) == (NONE, None) and len(tr.calls) == 2


def test_client_reports_network_errors_without_caching(tmp_path):
    tr = FakeTransport([(0, None, "network"), (500, None, None)])
    client = LyricsClient(tr, LyricsCache(tmp_path))
    assert fetch(client) == (None, "Sem conexão com o LRCLIB")
    assert fetch(client) == (None, "O LRCLIB não respondeu")
    assert not list(tmp_path.glob("*.json"))


# ---------------------------------------------------------------- a aba (precisa de display)
needs_display = pytest.mark.skipif(not os.environ.get("WAYLAND_DISPLAY"), reason="sem display")


@pytest.fixture
def view():
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    Gtk.init()
    from hyprspot.state import AppState
    from hyprspot.ui.expanded import ExpandedView

    class NoArt:
        def load(self, url, cb):
            pass

    state, cmds, retries = AppState(), [], []
    v = ExpandedView(state, lambda n, f: cmds.append((n, f)), lambda *_: None, lambda: None, lambda: None,
                     NoArt(), on_retry_lyrics=lambda: retries.append(1))
    return state, v, cmds, retries


def play(state, track=T, pos=0):
    from hyprspot.state import Playback
    state.set_playback(Playback(connected=True, status="paused", track=track, position_ms=pos))


@needs_display
def test_lyrics_tab_messages(view):
    state, v, _cmds, retries = view
    ly = v.lyrics
    assert ly.msg_title.get_label() == "Nada tocando"
    play(state)
    assert ly.msg_title.get_label() == "Procurando a letra…"
    state.set_lyrics(T.uri, "ok", NONE)
    assert ly.msg_title.get_label() == "Sem letra para esta música" and "Highway Star" in ly.msg_sub.get_label()
    state.set_lyrics(T.uri, "ok", Lyrics(instrumental=True))
    assert ly.msg_title.get_label() == "Instrumental"
    state.set_lyrics(T.uri, "error", None, "Sem conexão com o LRCLIB")
    assert ly.retry.get_visible()
    ly.retry.emit("clicked")
    assert retries == [1]
    state.set_lyrics("spotify:track:outra", "ok", Lyrics(plain=("x",)))
    assert ly.msg_title.get_label() == "Procurando a letra…"  # letra de outra faixa não aparece


@needs_display
def test_synced_lyrics_highlight_and_seek(view):
    state, v, cmds, _ = view
    ly = v.lyrics
    play(state, pos=2500)
    state.set_lyrics(T.uri, "ok", Lyrics(lines=((1000, "um"), (2000, "dois"), (3000, ""), (4000, "quatro"))))
    assert ly.stack.get_visible_child_name() == "lines" and ly.head.get_label() == "Sincronizada"
    assert ly.current() == 1
    ly._lines and ly._rows[3].emit("clicked")
    assert cmds[-1] == ("seek", {"position_ms": 4000})
    assert ly._rows[2].get_child().get_label() == "♪"


@needs_display
def test_plain_lyrics_and_tab_keys(view):
    from gi.repository import Gdk
    state, v, _cmds, _ = view
    play(state)
    state.set_lyrics(T.uri, "ok", Lyrics(plain=("a", "", "b")))
    assert v.lyrics.head.get_label() == "Sem sincronia" and len(v.lyrics._rows) == 3
    assert v.tab_names == ("playlists", "search", "lyrics")
    v._on_key(None, Gdk.KEY_l, 0, 0)
    assert state.tab == "lyrics" and v.stack.get_visible_child_name() == "lyrics"
    v._on_key(None, Gdk.KEY_Tab, 0, 0)
    assert state.tab == "playlists"
    v.set_lyrics_enabled(False)
    v._on_key(None, Gdk.KEY_l, 0, 0)
    assert state.tab == "playlists"
