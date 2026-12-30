"""Genres: one taxonomy for the pools, the DJ's style profiles and the stems worker.
Each song gets a family, a style where known, its source and confidence. Evidence, strongest first:
its own tag (not a dance tag at an impossible tempo); its album folder / artist; its sound (AudioSet scores
and fingerprint against songs of known genre). New genre: add a family, tag words and classes below."""
from __future__ import annotations

import collections
import math
import re

import numpy as np

# family: label, dance (a DJ beat-mixing family), tempo range for the tempo check (None = no check)
FAMILIES: dict[str, dict] = {
    "house":      {"label": "House", "dance": True, "bpm": (112, 135)},
    "techno":     {"label": "Techno", "dance": True, "bpm": (118, 150)},
    "trance":     {"label": "Trance", "dance": True, "bpm": (122, 145)},
    "garage":     {"label": "UK Garage", "dance": True, "bpm": (125, 140)},
    "disco":      {"label": "Disco & Nu-Disco", "dance": True, "bpm": (105, 130)},
    "edm":        {"label": "EDM / Big Room", "dance": True, "bpm": (120, 150)},
    "hard":       {"label": "Hard Dance / Hard Bass", "dance": True, "bpm": (140, 180)},
    "dnb":        {"label": "Drum & Bass", "dance": True, "bpm": None},
    "bass":       {"label": "Dubstep / Bass", "dance": True, "bpm": None},
    "afro":       {"label": "Afrobeats & Amapiano", "dance": True, "bpm": None},
    "dance_pop":  {"label": "Dance-Pop", "dance": False, "bpm": None},
    "electronic": {"label": "Electronic / Downtempo", "dance": False, "bpm": None},
    "pop":        {"label": "Pop", "dance": False, "bpm": None},
    "hiphop":     {"label": "Hip Hop / Rap", "dance": False, "bpm": None},
    "rnb":        {"label": "R&B / Soul", "dance": False, "bpm": None},
    "latin":      {"label": "Latin & Caribbean", "dance": False, "bpm": None},
    "rock":       {"label": "Rock / Alternative", "dance": False, "bpm": None},
    "indian":     {"label": "Indian / Bollywood", "dance": False, "bpm": None},
    "soundtrack": {"label": "Soundtrack", "dance": False, "bpm": None},
    "classical":  {"label": "Classical / New Age", "dance": False, "bpm": None},
    "jazz":       {"label": "Jazz & Blues", "dance": False, "bpm": None},
    "folk":       {"label": "Folk & Country", "dance": False, "bpm": None},
}
STYLES = {  # (family, style): label
    ("house", "deep"): "Deep House", ("house", "tech"): "Tech House", ("house", "afro"): "Afro House",
    ("house", "melodic"): "Melodic House", ("house", "progressive"): "Progressive House",
    ("house", "electro"): "Electro House", ("house", "bass"): "Bass House", ("house", "future"): "Future House",
    ("house", "tribal"): "Tribal House", ("house", "disco"): "Disco / Funky House", ("house", "tropical"): "Tropical House",
    ("house", "acid"): "Acid House", ("techno", "melodic"): "Melodic Techno", ("trance", "progressive"): "Progressive Trance",
    ("trance", "vocal"): "Vocal Trance", ("trance", "psy"): "Psytrance", ("electronic", "ambient"): "Ambient",
    ("electronic", "downtempo"): "Downtempo", ("indian", "remix"): "Bollywood Remix",
}
UNKNOWN = "unknown"

# ---------------------------------------------------------------- tags
# First match wins: (regex, family, style, strength). 1 = says what the song is; 0.5 = broad (Electronic...).
_R = re.compile
TAG_RULES: list[tuple] = [
    (_R(r"\b(uk ?garage|2[ -]?step|speed garage)\b"), "garage", None, 1.0),
    (_R(r"\bamapiano\b"), "afro", None, 1.0),
    (_R(r"\bhouse\b"), "house", None, 1.0),
    (_R(r"\btechno\b"), "techno", None, 1.0),
    (_R(r"\btrance\b"), "trance", None, 1.0),
    (_R(r"\b(drum ?(&|and|n|'n'|’n’)? ?bass|dnb|d&b|jungle|liquid funk)\b"), "dnb", None, 1.0),
    (_R(r"\b(dubstep|brostep|riddim|future bass|bass music|midtempo|edm trap)\b"), "bass", None, 1.0),
    (_R(r"\b(hardstyle|hard ?bass|hardcore|hard dance|gabber|jumpstyle|rawstyle)\b"), "hard", None, 1.0),
    (_R(r"\b(big room|mainstage|future bounce|melbourne bounce|edm|festival|moombahton|electro ?swing)\b"), "edm", None, 1.0),
    (_R(r"\b(nu[ -]?disco|disco|boogie)\b"), "disco", None, 1.0),
    (_R(r"\b(afro ?beats?|afrobeat|afropop|afro|african)\b"), "afro", None, 1.0),
    (_R(r"\b(dance[ -]?pop|electro ?pop|synth[ -]?pop|euro ?dance|eurodance|europop)\b"), "dance_pop", None, 1.0),
    (_R(r"\b(downtempo|chill ?out|chillout|chill|lo[ -]?fi|trip[ -]?hop)\b"), "electronic", "downtempo", 1.0),
    (_R(r"\b(ambient)\b"), "electronic", "ambient", 1.0),
    (_R(r"\b(idm|electronica)\b"), "electronic", None, 1.0),
    (_R(r"\b(bollywood|filmi|indian|bhangra|hindi|punjabi|tamil|telugu|desi|carnatic|hindustani|ghazal|sufi|qawwali)\b"), "indian", None, 1.0),
    (_R(r"(hip[ -]?hop|\brap\b|rusrap|\bdrill\b|\bgrime\b|嘻哈|饶舌)"), "hiphop", None, 1.0),
    (_R(r"(r ?& ?b|\br ?n ?b\b|\br b\b|rhythm ?(and|&) ?blues|\bsoul\b|neo[ -]?soul)"), "rnb", None, 1.0),
    (_R(r"\b(reggaeton|dancehall|dance hall|reggae|latin|salsa|bachata|cumbia|soca|dembow|baile|merengue|samba)\b"), "latin", None, 1.0),
    (_R(r"\b(alternative pop|indie pop|dream pop|art pop|k-?pop|j-?pop|cantopop|mandopop|c-?pop|ruspop|russian pop|french pop|latin pop|pop)\b"), "pop", None, 1.0),
    (_R(r"\b(chanson|ballad|schlager|singer.?songwriter)\b"), "pop", None, 1.0),
    (_R(r"\b(rock|metal|punk|grunge|emo|shoegaze|post-?rock|hardcore punk)\b"), "rock", None, 1.0),
    (_R(r"\b(soundtrack|film|score|ost|video game|games|musical|anime)\b"), "soundtrack", None, 1.0),
    (_R(r"\b(classi\w*|orchestra\w*|opera|baroque|neo-?classical|new age|contemporary classical)\b"), "classical", None, 1.0),
    (_R(r"\b(jazz|blues|swing|bossa ?nova)\b"), "jazz", None, 1.0),
    (_R(r"\b(folk|country|bluegrass|americana|acoustic)\b"), "folk", None, 1.0),
    (_R(r"\b(funk)\b"), "disco", None, 0.5),
    (_R(r"\b(electro|electro ?dance|électro)\b"), "edm", None, 0.5),
    (_R(r"\b(electronic|électronique|elektronisch|electronique)\b"), "electronic", None, 0.5),
    (_R(r"\bdance\b"), "dance_pop", None, 0.5),
    (_R(r"\b(alternative|alternativ|indie)\b"), "rock", None, 0.5),
]
STYLE_RULES = [  # within a family, from the same tag text
    ("house", _R(r"\bdeep\b"), "deep"), ("house", _R(r"\btech\b"), "tech"), ("house", _R(r"\bafro\b"), "afro"),
    ("house", _R(r"\bmelodic\b"), "melodic"), ("house", _R(r"\bprogressive\b"), "progressive"),
    ("house", _R(r"\belectro\b"), "electro"), ("house", _R(r"\bbass house\b"), "bass"),
    ("house", _R(r"\bfuture house\b"), "future"), ("house", _R(r"\btribal\b"), "tribal"),
    ("house", _R(r"\b(disco|funky)\b"), "disco"), ("house", _R(r"\btropical\b"), "tropical"),
    ("house", _R(r"\bacid\b"), "acid"), ("techno", _R(r"\bmelodic\b"), "melodic"),
    ("trance", _R(r"\bprogressive\b"), "progressive"), ("trance", _R(r"\bvocal\b"), "vocal"),
    ("trance", _R(r"\bpsy"), "psy"),
]
JUNK = _R(r"^(other|others|unknown|misc|various|mastermix|music|beautiful|dream|international|worldwide|world|uk|us|"
          r"asia|asian music|asian|compilation.*|\d[\d ]*|.*\.(com|net|org|in)\b.*|genre|none|default)$")


def split_tag(tag: str | None) -> list[str]:
    if not tag:
        return []
    return [p.strip().lower() for p in re.split(r"[;,/|\n]", tag) if p.strip()]


def parse_tag(tag: str | None) -> dict | None:
    """Family evidence from a raw genre tag: {family: score}, the best style, the strength."""
    parts = split_tag(tag)
    scores: dict[str, float] = collections.defaultdict(float)
    styles: dict[str, str] = {}
    strength = 0.0
    for i, p in enumerate(parts):
        if JUNK.match(p):
            continue
        w = 1.0 if i == 0 else 0.7  # the first genre in a list is usually the main one
        for rx, fam, style, s in TAG_RULES:
            if rx.search(p):
                scores[fam] += w * s
                strength = max(strength, s)
                if style and fam not in styles:
                    styles[fam] = style
                for f2, srx, st in STYLE_RULES:
                    if f2 == fam and fam not in styles and srx.search(p):
                        styles[fam] = st
                break
    if not scores:
        return None
    fam = max(scores, key=scores.get)
    return {"family": fam, "style": styles.get(fam), "scores": dict(scores), "strength": strength}


def family_from_label(value: str) -> tuple[str, str | None] | None:
    """A pool value like 'house', 'house/deep' or an old raw tag like 'House' -> (family, style)."""
    v = (value or "").strip().lower()
    if not v:
        return None
    if "/" in v and v.split("/")[0] in FAMILIES:
        f, s = v.split("/", 1)
        return f, s or None
    if v in FAMILIES:
        return v, None
    for f, d in FAMILIES.items():  # the names the page and the review sheet show ("Dance-Pop", "R&B / Soul")
        if d["label"].lower() == v:
            return f, None
    for (f, st), lb in STYLES.items():
        if lb.lower() == v:
            return f, st
    p = parse_tag(v)
    return (p["family"], p["style"]) if p else None


def tempo_ok(fam: str, bpm: float | None) -> bool:
    rng = FAMILIES.get(fam, {}).get("bpm")
    if not rng or not bpm:
        return True
    lo, hi = rng
    return lo - 2 <= bpm <= hi + 2


# ---------------------------------------------------------------- sound (AudioSet labels from the GPU worker)
AUDIOSET: dict[str, tuple[str, str | None, float]] = {  # display name -> (family, style, weight)
    "House music": ("house", None, 1.0), "Techno": ("techno", None, 1.0), "Trance music": ("trance", None, 1.0),
    "Drum and bass": ("dnb", None, 1.0), "Dubstep": ("bass", None, 1.0), "Electronic dance music": ("edm", None, 0.8),
    "Disco": ("disco", None, 1.0), "Funk": ("disco", None, 0.5), "Electronica": ("electronic", None, 0.8),
    "Ambient music": ("electronic", "ambient", 1.0), "Electronic music": ("electronic", None, 0.4),
    "Pop music": ("pop", None, 1.0), "Hip hop music": ("hiphop", None, 1.0), "Beatboxing": ("hiphop", None, 0.5),
    "Rock music": ("rock", None, 1.0), "Heavy metal": ("rock", None, 1.0), "Punk rock": ("rock", None, 1.0),
    "Grunge": ("rock", None, 1.0), "Progressive rock": ("rock", None, 1.0), "Rock and roll": ("rock", None, 1.0),
    "Psychedelic rock": ("rock", None, 1.0), "Rhythm and blues": ("rnb", None, 1.0), "Soul music": ("rnb", None, 1.0),
    "Reggae": ("latin", None, 1.0), "Ska": ("latin", None, 0.8), "Music of Latin America": ("latin", None, 1.0),
    "Salsa music": ("latin", None, 1.0), "Flamenco": ("latin", None, 0.8), "Music of Africa": ("afro", None, 0.8),
    "Afrobeat": ("afro", None, 1.0), "Country": ("folk", None, 1.0), "Bluegrass": ("folk", None, 1.0),
    "Folk music": ("folk", None, 1.0), "Jazz": ("jazz", None, 1.0), "Blues": ("jazz", None, 1.0),
    "Swing music": ("jazz", None, 1.0), "Classical music": ("classical", None, 1.0), "Opera": ("classical", None, 1.0),
    "New-age music": ("classical", None, 0.8), "Music of Bollywood": ("indian", None, 1.0),
    "Carnatic music": ("indian", None, 1.0), "Soundtrack music": ("soundtrack", None, 1.0),
    "Video game music": ("soundtrack", None, 1.0), "Theme music": ("soundtrack", None, 0.6),
    "Dance music": ("dance_pop", None, 0.4),
}


# ---------------------------------------------------------------- the decision
ART_SPLIT = re.compile(r",|&|\bfeat\.?|\bft\.?|\bx\b|\bvs\.?", re.I)


def artist_key(a: str | None) -> str:
    return ART_SPLIT.split(a or "")[0].strip().lower()


def album_key(rel: str) -> str | None:
    r = (rel or "").replace("\\", "/")
    return r.rsplit("/", 1)[0].lower() if "/" in r else None


def _vote(fams: list[tuple[str, str | None]]) -> tuple[str, str | None, float] | None:
    """Majority family of known songs (>= 2 songs, >= 60 %)."""
    if len(fams) < 2:
        return None
    c = collections.Counter(f for f, _ in fams)
    fam, n = c.most_common(1)[0]
    share = n / len(fams)
    if share < 0.6:
        return None
    sc = collections.Counter(s for f, s in fams if f == fam and s)
    style = sc.most_common(1)[0][0] if sc and sc.most_common(1)[0][1] / n >= 0.5 else None
    return fam, style, share


def classify(tracks: list[dict], sound: dict[int, dict] | None = None, emb: dict[int, np.ndarray] | None = None,
             k: int = 15, overrides: dict[int, tuple[str, str | None]] | None = None) -> dict[int, dict]:
    """tracks: [{id, rel, artist, genre, bpm, duration}]; sound: id -> {label: prob}; emb: id -> fingerprint;
    overrides: id -> (family, style) the user set (always wins). Returns id -> {family, style, src, conf, why}."""
    sound, emb = sound or {}, emb or {}
    res: dict[int, dict] = {}
    films = indian_songs(tracks)
    # 1. tags (+ the tempo check for dance families)
    for t in tracks:
        p = parse_tag(t.get("genre"))
        if not p:
            continue
        fam, style = p["family"], p["style"]
        if fam == "soundtrack" and t["id"] in films:  # "Films/Games; Bollywood": the film's language says more
            fam, style = "indian", None
        if FAMILIES[fam]["dance"] and not tempo_ok(fam, t.get("bpm")):
            # a dance tag at an impossible tempo: an album tag on an interlude, a remix in another style ...
            alts = sorted(((s, f) for f, s in p["scores"].items() if f != fam and tempo_ok(f, t.get("bpm"))), reverse=True)
            res[t["id"]] = {"family": None, "style": None, "src": "tag", "conf": 0.0, "strength": 0.4,
                            "why": f"tagged {FAMILIES[fam]['label']} but {t.get('bpm', 0):.0f} BPM",
                            "alt": alts[0][1] if alts else None}
            continue
        res[t["id"]] = {"family": fam, "style": style, "src": "tag", "conf": 0.95 if p["strength"] >= 1 else 0.55,
                        "strength": p["strength"], "why": f"tag '{t.get('genre')}'"}
    for tid, ov in (overrides or {}).items():  # corrections (yours, or looked up online) beat every other evidence
        fam, style = ov[0], ov[1]
        src, why = (ov[2], ov[3]) if len(ov) > 3 else ("you", "your correction")
        res[tid] = {"family": fam, "style": style, "src": src, "conf": 1.0, "strength": 2.0, "why": why}
    known = {i: r for i, r in res.items() if r["family"] and r["strength"] >= 1}
    # 2. album folder and artist votes from songs with clear tags
    by_album: dict[str, list] = collections.defaultdict(list)
    by_artist: dict[str, list] = collections.defaultdict(list)
    for t in tracks:
        r = known.get(t["id"])
        if r:
            a = album_key(t.get("rel", ""))
            if a:
                by_album[a].append((r["family"], r["style"]))
            by_artist[artist_key(t.get("artist"))].append((r["family"], r["style"]))
    # 3. sound: a classifier trained on the clearly tagged songs (genres weighted by count^-0.3 so pop doesn't win)
    bpm = {t["id"]: t.get("bpm") for t in tracks}
    model = SoundModel.fit({i: r["family"] for i, r in known.items()}, sound, emb, bpm) if emb else None

    def by_sound(tid: int) -> tuple[str, str | None, float, str] | None:
        if model is None or tid not in emb:
            return None
        probs = model.predict(tid, sound, emb, bpm)
        for fam, p in sorted(probs.items(), key=lambda kv: -kv[1]):
            if not FAMILIES[fam]["dance"] or tempo_ok(fam, bpm.get(tid)):
                return fam, None, round(p, 2), "sound"
        return None

    for t in tracks:
        tid = t["id"]
        r = res.get(tid)
        if r and r["family"] and r["strength"] >= 1:
            continue  # a clear tag wins
        alb = _vote(by_album.get(album_key(t.get("rel", "")) or "", []))
        art = _vote(by_artist.get(artist_key(t.get("artist")), []))
        cand = None
        for v, src in ((alb, "album"), (art, "artist")):
            if v and (not FAMILIES[v[0]]["dance"] or tempo_ok(v[0], t.get("bpm"))):
                cand = {"family": v[0], "style": v[1], "src": src, "conf": round(0.5 + 0.4 * v[2], 2),
                        "strength": 0.8, "why": f"{src}: {round(100 * v[2])}% {FAMILIES[v[0]]['label']}"}
                break
        s = by_sound(tid)
        if s and (not FAMILIES[s[0]]["dance"] or tempo_ok(s[0], t.get("bpm"))):
            snd = {"family": s[0], "style": s[1], "src": "sound", "conf": round(s[2], 2), "strength": 0.7,
                   "why": s[3]}
            # the sound decides when there is no tag / vote, or when it is much surer than a broad tag
            if cand is None or (cand["family"] != snd["family"] and snd["conf"] > 0.6 and cand["conf"] < 0.75):
                cand = snd if (cand is None or snd["conf"] >= 0.35) else cand
        if cand is None and r and r["family"]:
            cand = r  # a broad tag (Electronic, Dance) is better than nothing
        if cand is None and r and r.get("alt"):
            cand = {"family": r["alt"], "style": None, "src": "tag", "conf": 0.4, "strength": 0.4, "why": r["why"]}
        res[tid] = cand or {"family": UNKNOWN, "style": None, "src": "none", "conf": 0.0, "strength": 0.0,
                            "why": (r or {}).get("why", "no tag, no tagged songs by this artist, not listened yet")}
    for tid in films:  # sorted into Soundtrack by sound or by artist
        if res[tid]["family"] == "soundtrack" and tid not in (overrides or {}):
            res[tid] = {**res[tid], "family": "indian", "style": None, "conf": max(0.8, res[tid]["conf"]),
                        "why": "Indian film song (was Soundtrack)"}
    bollywood_remix(tracks, res, overrides or {})
    return {i: {k2: r.get(k2) for k2 in ("family", "style", "src", "conf", "why")} for i, r in res.items()}


# ---------------------------------------------------------------- Bollywood Remix
# Indian songs in a remix / club mix / mashup version. Tags are vague and the sound says Soundtrack or Pop, so
# they need Indian evidence plus a mix word in the title or file name, or a DJ among the artists.
INDIAN_TAG = _R(r"\b(bollywood|filmi|indian|bhangra|hindi|punjabi|desi|tollywood|ghazal|sufi|qawwali)\b", re.I)
MIX_WORDS = _R(r"\b(re-?mix(es|ed)?|mix|club|mash-?up|bootleg|rework|dj)\b", re.I)
REMIXER = _R(r"\b(dj|remix)\b", re.I)
_ARTISTS = _R(r"\s*(?:,|&|;|/|\bfeat\.?|\bft\.?|\bfeaturing\b|\bx\b|\bwith\b|\band\b)\s*", re.I)
NOT_INDIAN_ARTISTS = {"various artists", "dj snake", "ed sheeran", "qveen herby"}  # guests on an Indian song


def _artists(a: str | None) -> set[str]:
    return {p.strip().lower() for p in _ARTISTS.split(a or "") if p and len(p.strip()) > 2}


def indian_songs(tracks: list[dict]) -> set[int]:
    """Songs with Indian evidence besides their sound: a word in the tag or path, an artist of such a song, or an
    album folder at least half Indian (2+ songs). Keeps them out of Soundtrack."""
    def keys(t):
        return {re.sub(r"[.\s]+", "", a) for a in _artists(t.get("artist")) - NOT_INDIAN_ARTISTS}
    out = {t["id"] for t in tracks if INDIAN_TAG.search(t.get("genre") or "") or INDIAN_TAG.search(t.get("rel") or "")}
    sure = set().union(*(keys(t) for t in tracks if t["id"] in out))
    out |= {t["id"] for t in tracks if keys(t) & sure}
    albums: dict[str, list[int]] = collections.defaultdict(list)
    for t in tracks:
        a = album_key(t.get("rel", ""))
        if a:
            albums[a].append(t["id"])
    for ids in albums.values():
        n = sum(i in out for i in ids)
        if n >= 2 and n >= len(ids) / 2:
            out.update(ids)
    return out


def bollywood_remix(tracks: list[dict], res: dict[int, dict], overrides: dict[int, tuple]) -> int:
    """Moves Bollywood remixes into (indian, remix), in place. Returns how many songs are in it."""
    def indian(t, r):
        return bool(INDIAN_TAG.search(t.get("genre") or "")) or (
            r is not None and r.get("family") == "indian" and r.get("src") != "sound")
    sure = set()
    for t in tracks:
        if indian(t, res.get(t["id"])):
            sure |= _artists(t.get("artist"))
    sure -= NOT_INDIAN_ARTISTS
    n = 0
    for t in tracks:
        tid = t["id"]
        r = res.get(tid)
        ov = overrides.get(tid)
        if ov and not (ov[0] == "indian" and ov[1] in (None, "remix")):
            continue  # a correction to another genre wins
        if not (indian(t, r) or _artists(t.get("artist")) & sure):
            continue
        name = (t.get("rel") or "").replace("\\", "/").rsplit("/", 1)[-1]
        if not (MIX_WORDS.search(t.get("title") or "") or MIX_WORDS.search(name) or REMIXER.search(t.get("artist") or "")):
            continue
        was = label((r or {}).get("family"), (r or {}).get("style"))
        res[tid] = {"family": "indian", "style": "remix", "src": (r or {}).get("src") or "tag",
                    "conf": max(0.8, (r or {}).get("conf") or 0.0), "strength": 1.0,
                    "why": "Bollywood song in a remix / mix version" + (f" (was {was})" if was != "Indian / Bollywood" else "")}
        n += 1
    return n


class SoundModel:
    """Multinomial logistic regression (L2, L-BFGS) on [fingerprint, AudioSet genre scores, tempo]."""
    TEMPO_CENTRES = (90, 100, 110, 118, 124, 128, 132, 138, 145, 172)
    C = 0.01
    BALANCE = 0.3
    DIMS = None  # optional PCA of the fingerprint before training (tested: no faster, no better)
    MIN_PER_CLASS = 20  # a genre needs this many confirmed songs before the model may predict it

    def __init__(self, classes, mu, sd, W, P=None, pmu=None):
        self.classes, self.mu, self.sd, self.W, self.P, self.pmu = classes, mu, sd, W, P, pmu

    @classmethod
    def features(cls, tid, sound, emb, bpm):
        lab = sound.get(tid) or {}
        b = bpm.get(tid) or 0.0
        tempo = [math.exp(-((b - c) / 6.0) ** 2) for c in cls.TEMPO_CENTRES]
        return np.concatenate([emb[tid], [lab.get(n, 0.0) for n in AUDIOSET_NAMES], tempo]).astype(np.float64)

    @classmethod
    def fit(cls, labels: dict[int, str], sound, emb, bpm) -> "SoundModel | None":
        from scipy.optimize import minimize
        ids = [i for i in labels if i in emb]
        cnt = collections.Counter(labels[i] for i in ids)
        classes = sorted(f for f, n in cnt.items() if n >= cls.MIN_PER_CLASS)
        ids = [i for i in ids if labels[i] in classes]
        if len(classes) < 2:
            return None
        X = np.stack([cls.features(i, sound, emb, bpm) for i in ids])
        P = pmu = None
        if cls.DIMS:  # PCA of the fingerprint part, learned from every listened song (not only the tagged ones)
            E = np.stack(list(emb.values())).astype(np.float64)
            pmu = E.mean(0)
            _, _, Vt = np.linalg.svd(E - pmu, full_matrices=False)
            P = Vt[: cls.DIMS].T
            X = np.hstack([(X[:, :E.shape[1]] - pmu) @ P, X[:, E.shape[1]:]])
        mu, sd = X.mean(0), X.std(0) + 1e-6
        X = np.hstack([(X - mu) / sd, np.ones((len(X), 1))])
        y = np.array([classes.index(labels[i]) for i in ids])
        w = np.array([cnt[labels[i]] ** -cls.BALANCE for i in ids])
        w *= len(w) / w.sum()
        Y = np.zeros((len(y), len(classes)))
        Y[np.arange(len(y)), y] = 1.0
        d, k = X.shape[1], len(classes)

        def f(theta):
            W = theta.reshape(d, k)
            Zs = X @ W
            Zs -= Zs.max(1, keepdims=True)
            P = np.exp(Zs)
            P /= P.sum(1, keepdims=True)
            loss = -cls.C * np.sum(w * np.log(np.clip((P * Y).sum(1), 1e-12, None))) + 0.5 * np.sum(W[:-1] ** 2)
            G = cls.C * X.T @ ((P - Y) * w[:, None])
            G[:-1] += W[:-1]
            return loss, G.ravel()

        r = minimize(f, np.zeros(d * k), jac=True, method="L-BFGS-B", options={"maxiter": 500})
        return cls(classes, mu, sd, r.x.reshape(d, k), P, pmu)

    def predict(self, tid, sound, emb, bpm) -> dict[str, float]:
        x = self.features(tid, sound, emb, bpm)
        if self.P is not None:
            n = self.P.shape[0]
            x = np.concatenate([(x[:n] - self.pmu) @ self.P, x[n:]])
        x = (x - self.mu) / self.sd
        z = np.append(x, 1.0) @ self.W
        p = np.exp(z - z.max())
        p /= p.sum()
        return {c: float(v) for c, v in zip(self.classes, p)}


AUDIOSET_NAMES = sorted(AUDIOSET)


def label(family: str | None, style: str | None = None) -> str:
    if not family or family == UNKNOWN:
        return "Unsorted"
    if style and (family, style) in STYLES:
        return STYLES[(family, style)]
    return FAMILIES.get(family, {}).get("label", family)
