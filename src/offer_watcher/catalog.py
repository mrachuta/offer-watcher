"""Local Rebrickable catalog loader and conservative vintage set matching."""
import csv
import gzip
import html
import re
import zlib
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

CATALOG_FILES = {'sets': 'sets.csv.gz', 'themes': 'themes.csv.gz'}
_REQUIRED_COLUMNS = {
    'sets': frozenset(('set_num', 'name', 'year', 'theme_id')),
    'themes': frozenset(('id', 'name', 'parent_id')),
}


@dataclass(frozen=True)
class CatalogPolicy:
    """Per-watcher vintage policy supplied from configuration."""
    min_year: int = 1994
    max_year: int = 2002
    excluded_themes: tuple[str, ...] = ()

    def __post_init__(self):
        if self.min_year > self.max_year:
            raise ValueError('min_year/max_year bounds are invalid')
        object.__setattr__(self, 'excluded_themes',
                           tuple(str(name).strip() for name in self.excluded_themes
                                 if str(name).strip()))

    def excluded_theme_names(self):
        return frozenset(name.casefold() for name in self.excluded_themes)

_THEME_WORDS = (r'system|city|space|adventure(?:rs|s)?|ninja|castle|pirates?|classic|'
                r'rock\s+raiders?|insectoids|star\s+wars|rescue|res[- ]?q|divers|western|'
                r'aquazone|aquanauts|friends|town|time\s+cruisers?')
_NUMBER = re.compile(r'(?<![\w-])(\d{3,8}(?:-\d+)?)(?![\w-])')
_ANCHOR = re.compile(
    r'\b(?:lego(?:[\s:–-]+(?:' + _THEME_WORDS + r'))*|zestaw\w*|set|nr|numer)[\s.:#–-]*$')
_LEADING = re.compile(r'\s+lego\b')
_CONTINUATION = re.compile(r'\s*(?:[,/+&]|\bi\b|\boraz\b|\bor\b)\s*')
_NON_SET_AFTER = re.compile(
    r'^\s*(?:zł|zl|pln|usd|eur|€|\$|pcs\b|szt\b|szt\.|element\w*|klock\w*|'
    r'częś\w*|czesci\w*|czesc\w*|part\w*|rok\w*\b|r\.)')
_FIGURE = r'(?:minifig\w*|figur(?:ka|ki|ek|kę|ką|kami|kom|kach)|(?:mini[- ]?)?figures?|postaci)'
_GADGET = (r'(?:brelok\w*|brelocz\w*|key[- ]?chains?|keyrings?|kub(?:ek|k\w*)|mugs?|'
           r'ksi[ąa][żz]k\w*|ksi[ąa][żz]ek|books?|gad[żz]et\w*|merchandise|'
           r'd[łl]ugopis\w*|notes\w*|zegarek|zegarki|watches?|naklejk\w*)')
_BOX = r'(?:pude[łl]k\w*|box(?:es)?)'
_MANUAL = r'(?:instrukcj\w*|manual(?:s|e)?|instructions?)'
_PARTS = r'(?:cz[ęe][śs]ci\w*|cz[ęe][śs]ć|czesci\w*|czesc\w*|parts?)'
_ACCESSORY_NOUN = rf'(?:{_FIGURE}|{_GADGET}|{_BOX}|{_MANUAL}|{_PARTS})'
_NON_SET_PRODUCT = rf'(?:(?:zestaw|komplet|pakiet|lot|set(?:\s+of)?)\s+{_FIGURE}|{_FIGURE}|{_GADGET})'
_NON_SET_TITLE = re.compile(
    rf'^(?:(?:klocki|lego|{_THEME_WORDS})[\s:–-]+)*(?:{_NON_SET_PRODUCT})\b'
    rf'|(?:–|—|\s-|:)\s*{_NON_SET_PRODUCT}\b(?!\s+(?:w\s+(?:komplecie|zestawie)|included)\b)'
    rf'|\b{_FIGURE}\s+(?:z|do|from|for)\s+(?:zestaw\w*|set)\b')
# Explicit-only markers ("tylko pudełko", "same figurki", "only instructions").
# A preceding "nie"/"not" is checked separately so "nie tylko pudełko" stays a set.
_ONLY = r'(?:tylko|wyłącznie|jedynie|sam[aeo]?|only|just)'
_ONLY_BEFORE = re.compile(
    rf'(?P<neg>\b(?:nie|not)\s+)?\b{_ONLY}\s+(?:a\s+|an\s+|the\s+)?{_ACCESSORY_NOUN}\b')
_ONLY_AFTER = re.compile(rf'\b{_ACCESSORY_NOUN}\s+(?:only|just)\b')
_INCLUSION_CUE = re.compile(
    r'\b(?:z|ze|with|and|i|oraz|plus|bez|without|no|brak|brakuje|missing|niekomplet\w*|'
    r'incomplete|complete|komplet\w*|includes?|including|dołącz\w*|dołacz\w*|'
    r'w\s+komplecie|w\s+zestawie)\b|[+&]')
_ACCESSORY_PHRASES = re.compile(
    r'\bpust[ey]\s+pude[łl]k\w*\b'
    r'|\bempty\s+box(?:es)?\b'
    rf'|\b{_MANUAL}\s+(?:do|for)\s+(?:zestawu\s+)?(?:lego\b|\d{{3,8}}(?:-\d+)?\b)'
    r'|\b(?:na|for)\s+(?:cz[ęe][śs]ci\w*|czesci\w*|parts?)\b'
    r'|\b(?:figurki|minifigurki|figures?|minifigs?)\s+i\s+akcesoria\b'
    r'|\b(?:figures?|minifigs?)\s+and\s+accessories\b')
# Legacy bare-ending manual titles, but not inclusion/negation mentions such as
# "LEGO 1001 with instructions" or "LEGO 1001 no instructions".
_MANUAL_END = re.compile(
    r'(?:^|[\s,;:–—-])(?P<manual>instrukcja|instrukcje|instructions?|manual(?:s)?)'
    r'(?:\s+(?:z|from)\s+\d{4}.*)?\s*$')
# Explicit accessory lists such as "LEGO 1001 pudełko i instrukcja".
_ACCESSORY_LIST = re.compile(
    rf'(?:^|[\s,;:–—-])(?:{_ACCESSORY_NOUN})'
    rf'(?:(?:\s*[,/+&]\s*|\s+(?:i|oraz|and)\s+)(?:{_ACCESSORY_NOUN}))+\s*$')
_SET_CONTENT = re.compile(
    r'\b(?:klock\w*|klocek|bricks?|element\w*|pieces?)\b'
    r'|\b(?:komplet\w*|complete)\s+(?:zestaw\w*|set\w*)\b'
    r'|\b(?:zestaw\w*|set)\s+(?:komplet\w*|complete|included)\b'
    r'|\b(?:pełn\w*|cał\w*|full)\s+(?:zestaw\w*|set)\b')
_NEGATION_BEFORE = re.compile(
    r'\b(?:bez|brak|brakuje|missing|no|without|not|nie)\b(?:\s+\S+){0,2}\s*$')


def _mentions_set_content(text):
    for match in _SET_CONTENT.finditer(text):
        if not _NEGATION_BEFORE.search(text[:match.start()]):
            return True
    return False


def _is_accessory_only(text):
    if _mentions_set_content(text):
        return False
    if _NON_SET_TITLE.search(text) or _ACCESSORY_PHRASES.search(text):
        return True
    manual_end = _MANUAL_END.search(text)
    if manual_end and not _INCLUSION_CUE.search(text[:manual_end.start()]):
        return True
    for match in _ONLY_BEFORE.finditer(text):
        if match.group('neg') is None:
            return True
    for match in _ONLY_AFTER.finditer(text):
        if not _INCLUSION_CUE.search(text[:match.start()]):
            return True
    for match in _ACCESSORY_LIST.finditer(text):
        if not _INCLUSION_CUE.search(text[:match.start()]):
            return True
    return False


@dataclass(frozen=True)
class SetRecord:
    set_num: str
    name: str
    year: int
    theme_id: str
    img_url: str = ''


@dataclass(frozen=True)
class ThemeRecord:
    id: str
    name: str
    parent_id: str | None


@dataclass(frozen=True)
class CatalogDecision:
    """Result of conservative identity extraction: eligible, accessory-only, rejected, ambiguous, or missing."""
    status: str
    set_nums: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()


def _read_gz_csv(path, label):
    path = Path(path)
    if not path.is_file():
        raise ValueError(f'Catalog {label} file is not an existing file: {path}')
    try:
        with gzip.open(path, 'rt', encoding='utf-8-sig', newline='') as file:
            reader = csv.DictReader(file)
            if reader.fieldnames is None:
                raise ValueError(f'Invalid catalog {label} CSV: missing header')
            missing = _REQUIRED_COLUMNS[label] - set(reader.fieldnames)
            if missing:
                raise ValueError(f'Invalid catalog {label} CSV columns; missing: '
                                 + ', '.join(sorted(missing)))
            rows = []
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError(f'Invalid catalog {label} CSV row shape')
                rows.append(row)
            return rows
    except ValueError:
        raise
    except (OSError, EOFError, zlib.error, UnicodeDecodeError, csv.Error) as exc:
        raise ValueError(f'Unable to read catalog {label} file: {exc}') from exc


def _field(row, name, label):
    value = row.get(name, '')
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Invalid catalog {label} CSV: empty {name}')
    return value.strip()


def _theme_graph(rows):
    themes = {}
    for row in rows:
        theme_id = _field(row, 'id', 'themes')
        key = theme_id.casefold()
        if key in themes:
            raise ValueError(f'Invalid catalog themes CSV: duplicate id {theme_id!r}')
        parent = row.get('parent_id', '')
        if not isinstance(parent, str):
            raise ValueError('Invalid catalog themes CSV: non-text parent_id')
        parent_id = parent.strip() or None
        themes[key] = ThemeRecord(theme_id, _field(row, 'name', 'themes'), parent_id)
    parent_keys = {}
    for key, theme in themes.items():
        if theme.parent_id is not None:
            parent_key = theme.parent_id.casefold()
            if parent_key == key:
                raise ValueError(f'Invalid catalog themes CSV: self parent for {theme.id!r}')
            if parent_key not in themes:
                raise ValueError(f'Invalid catalog themes CSV: missing parent {theme.parent_id!r}')
            parent_keys[key] = parent_key
    for key in themes:
        node, trail = key, set()
        while node is not None:
            if node in trail:
                raise ValueError('Invalid catalog themes CSV: theme ancestry cycle')
            trail.add(node)
            node = parent_keys.get(node)
    return themes, parent_keys


def _excluded_map(themes, parent_keys, names):
    excluded_names = frozenset(name.casefold() for name in names)
    excluded = {}
    for key in themes:
        node, trail = key, []
        while node is not None and node not in excluded:
            trail.append(node)
            node = parent_keys.get(node)
        result = bool(node and excluded[node])
        for visited in reversed(trail):
            result = result or themes[visited].name.casefold() in excluded_names
            excluded[visited] = result
    return excluded


def _theme_rows(rows):
    """Compatibility helper: parsed themes and an exclusion map with no policy."""
    themes, parent_keys = _theme_graph(rows)
    return themes, _excluded_map(themes, parent_keys, ())


def _set_rows(rows, themes):
    sets = []
    seen = set()
    for row in rows:
        set_num = _field(row, 'set_num', 'sets')
        key = set_num.casefold()
        if key in seen:
            raise ValueError(f'Invalid catalog sets CSV: duplicate set_num {set_num!r}')
        seen.add(key)
        year_text = _field(row, 'year', 'sets')
        try:
            year = int(year_text)
        except ValueError as exc:
            raise ValueError(f'Invalid catalog sets CSV: invalid year {year_text!r}') from exc
        if year <= 0:
            raise ValueError(f'Invalid catalog sets CSV: invalid year {year_text!r}')
        theme_id = _field(row, 'theme_id', 'sets')
        if theme_id.casefold() not in themes:
            raise ValueError(f'Invalid catalog sets CSV: unknown theme_id {theme_id!r}')
        img_url = str(row.get('img_url') or '').strip()
        if not img_url.startswith('https://cdn.rebrickable.com/'):
            img_url = ''
        sets.append(SetRecord(set_num, _field(row, 'name', 'sets'), year, theme_id, img_url))
    return sets


class Catalog:
    """All-years set index with a configurable vintage policy."""

    def __init__(self, sets, themes, policy=None):
        theme_rows = [ThemeRecord(str(t.id), str(t.name), t.parent_id) for t in themes]
        set_rows = list(sets)
        themes_by_id, parent_keys = _theme_graph([
            {'id': t.id, 'name': t.name, 'parent_id': t.parent_id or ''} for t in theme_rows])
        sets = _set_rows([{
            'set_num': s.set_num, 'name': s.name, 'year': str(s.year), 'theme_id': s.theme_id,
            'img_url': getattr(s, 'img_url', ''),
        } for s in set_rows], themes_by_id)
        self._setup(themes_by_id, parent_keys, sets, policy)

    def _setup(self, themes_by_id, parent_keys, sets, policy):
        self.policy = policy or CatalogPolicy()
        self.themes = themes_by_id
        self._theme_parent_keys = parent_keys
        self._excluded_themes = _excluded_map(
            self.themes, self._theme_parent_keys, self.policy.excluded_themes)
        self._anchor_re = self._build_anchor_re()
        self.sets = sets
        self.by_num = defaultdict(list)
        self.by_name = defaultdict(list)
        for row in self.sets:
            self.by_num[row.set_num.split('-', 1)[0].casefold()].append(row)
            if len(row.name.strip()) >= 5:
                self.by_name[row.name.casefold()].append(row)

    def _build_anchor_re(self):
        names = set()
        for theme in self.themes.values():
            phrase = ' '.join(str(theme.name).casefold().split())
            if phrase:
                names.add(phrase)
        for name in self.policy.excluded_themes:
            phrase = ' '.join(str(name).casefold().split())
            if phrase:
                names.add(phrase)
        parts = [r'\s+'.join(re.escape(word) for word in phrase.split())
                 for phrase in sorted(names, key=lambda value: (-len(value), value))]
        themes = _THEME_WORDS + ('|' + '|'.join(parts) if parts else '')
        return re.compile(
            r'\b(?:lego(?:[\s:–-]+(?:' + themes + r'))*|zestaw\w*|set|nr|numer)[\s.:#–-]*$')

    def with_policy(self, policy):
        """Return a lightweight view of this catalog evaluated under ``policy``."""
        if not isinstance(policy, CatalogPolicy):
            raise ValueError('policy must be a CatalogPolicy')
        if policy == self.policy:
            return self
        view = object.__new__(type(self))
        view.policy = policy
        view.themes = self.themes
        view._theme_parent_keys = self._theme_parent_keys
        view._excluded_themes = _excluded_map(
            self.themes, self._theme_parent_keys, policy.excluded_themes)
        view._anchor_re = view._build_anchor_re()
        view.sets = self.sets
        view.by_num = self.by_num
        view.by_name = self.by_name
        return view

    def _excluded(self, row):
        return self._excluded_themes.get(row.theme_id.casefold(), True)

    def _eligible_row(self, row):
        return (self.policy.min_year <= row.year <= self.policy.max_year
                and not self._excluded(row))

    def _context_excluded(self, text):
        lowered = (text or '').casefold()
        for name in self.policy.excluded_themes:
            words = [re.escape(part) for part in name.casefold().split()]
            if words and re.search(r'\b' + r'\s+'.join(words) + r'[\s.:#–-]*$', lowered):
                return True
        return False

    def _row_for_token(self, token, text):
        base = token.split('-', 1)[0]
        rows = list(self.by_num.get(base, ()))
        if '-' in token:
            rows = [row for row in rows if row.set_num.casefold() == token.casefold()]
            return ('matched', rows[0]) if len(rows) == 1 else (None, None)
        if len(rows) == 1:
            return 'matched', rows[0]
        if len(rows) > 1:
            named = [row for row in rows
                     if re.search(r'(?<!\w)' + re.escape(row.name.casefold()) + r'(?!\w)', text)]
            if len(named) == 1:
                return 'matched', named[0]
            return 'ambiguous', base
        return None, None

    def classify(self, title):
        """Classify a listing title; only a unique, strongly evidenced identity can reject."""
        if not isinstance(title, str) or not title.strip():
            return CatalogDecision('missing')
        text = re.sub(
            r'\s+', ' ',
            html.unescape(re.sub(r'<[^>]+>', ' ', title)).casefold()).strip()
        accessory_only = _is_accessory_only(text)
        candidates = {}
        ambiguous = set()
        previous = None
        for match in _NUMBER.finditer(text):
            before, after = text[:match.start()], text[match.end():]
            if _NON_SET_AFTER.match(after):
                continue
            base = match.group(1).split('-', 1)[0]
            if base not in self.by_num:
                continue
            context_excluded = self._context_excluded(before)
            anchored = bool(self._anchor_re.search(before)) or context_excluded
            leading = not before.strip() and bool(_LEADING.match(after))
            listed = previous is not None and bool(_CONTINUATION.fullmatch(text[previous:match.start()]))
            if not (anchored or leading or listed):
                continue
            previous = match.end()
            result, value = self._row_for_token(match.group(1), text)
            if result == 'matched' and isinstance(value, SetRecord):
                candidates[value.set_num] = (value, context_excluded)
            elif result == 'ambiguous' and isinstance(value, str):
                ambiguous.add(value)

        if not candidates and not ambiguous and re.search(r'\b(?:lego|klocki)\b', text):
            # Common listings put words between the brand/theme and the number
            # ("Lego Space Exploriens Hovertron 6815").  When no anchored number
            # matched, accept one unambiguous set-number-shaped token (4-6 digits
            # or an explicit -n suffix) that is not a unit/quantity/piece count.
            fallback = {}
            for match in _NUMBER.finditer(text):
                token = match.group(1)
                before, after = text[:match.start()], text[match.end():]
                if _NON_SET_AFTER.match(after):
                    continue
                if re.search(r'(?:zł|pln|szt\.?|element\w*|klock\w*|ilo[sś][ćc]\w*|wiek\w*|'
                             r'\blat\b|cm|mm)\s*$', before):
                    continue
                base = token.split('-', 1)[0]
                if base not in self.by_num:
                    continue
                if '-' not in token and not (4 <= len(base) <= 6):
                    continue
                outcome, value = self._row_for_token(token, text)
                if outcome == 'matched' and isinstance(value, SetRecord):
                    fallback[value.set_num] = value
            if len(fallback) == 1:
                value = next(iter(fallback.values()))
                candidates[value.set_num] = (value, self._context_excluded(text))

        if accessory_only:
            if len(candidates) <= 1 and not ambiguous:
                return CatalogDecision('accessory_only')
            # Mixed or ambiguous evidence keeps the broader veto pending.
            return CatalogDecision('missing')

        if not candidates and not ambiguous and not _NUMBER.search(text):
            name = re.sub(r'^(?:klocki\s+)?lego\s+', '', text).strip(' -–:')
            while name:
                rows = self.by_name.get(name, [])
                if len(name.split()) >= 2 and len(rows) == 1:
                    candidates[rows[0].set_num] = (rows[0], False)
                    break
                after = re.sub(r'^(?:' + _THEME_WORDS + r')[\s:–-]+', '', name)
                if name == after:
                    break
                name = after

        eligible = sorted(set_num for set_num, (row, context_excluded) in candidates.items()
                          if not context_excluded and self._eligible_row(row))
        if eligible:
            return CatalogDecision('eligible', tuple(eligible))
        if ambiguous:
            return CatalogDecision('ambiguous')
        if candidates:
            reasons = set()
            for row, context_excluded in candidates.values():
                if context_excluded or self._excluded(row):
                    reasons.add('excluded_theme')
                if not self.policy.min_year <= row.year <= self.policy.max_year:
                    reasons.add('year')
            return CatalogDecision('rejected', tuple(sorted(candidates)), tuple(sorted(reasons)))
        return CatalogDecision('missing')

    @classmethod
    def from_csv_gz(cls, sets_path, themes_path, policy=None):
        theme_rows = _read_gz_csv(themes_path, 'themes')
        set_rows = _read_gz_csv(sets_path, 'sets')
        themes_by_id, parent_keys = _theme_graph(theme_rows)
        sets = _set_rows(set_rows, themes_by_id)
        catalog = cls.__new__(cls)
        catalog._setup(themes_by_id, parent_keys, sets, policy)
        return catalog


def load_catalog(sets_path, themes_path, policy=None):
    return Catalog.from_csv_gz(sets_path, themes_path, policy=policy)


def load_catalog_dir(directory, policy=None):
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError(f'Catalog path is not a directory: {directory}')
    return load_catalog(directory / CATALOG_FILES['sets'],
                        directory / CATALOG_FILES['themes'], policy=policy)
