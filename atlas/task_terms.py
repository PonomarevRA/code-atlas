"""Deterministic query planning for local task search. No prompts or external requests."""
from functools import lru_cache
import re


_WORDS = re.compile(r'[\w]+(?:[./:-][\w]+)*')
_STOP = frozenset("""
a an and are as at by can calls call called do does for from get how in is it of on or return
returns show that the this to type what when where which who with find uses used locate
function functions method methods file files class tests test code implementation configuration
в во к на от у о по при где когда из это как что чем кто какой какая какой какие каких который
метод метода методе функцию функция функции код класс класса как найти покажи определён
объявлен вызывается вызывают вызывает возвращает результат тип типа имя файл файле тесты
тест конфигурация конфигурации настройки работает для или есть и его ли за с со мне
""".split())
# Small bilingual navigation vocabulary. Keep identifiers intact and never infer an edge.
_ALIASES = (
    ('кэш', 'cache'), ('кеш', 'cache'), ('очеред', 'queue'), ('топик', 'topic'),
    ('кафк', 'kafka'), ('отмен', 'cancel'), ('обработчик', 'handler'),
    ('тайм-аут', 'timeout'), ('таймаут', 'timeout'), ('загруз', 'load'),
    ('сохран', 'save'), ('расчёт', 'calculat'), ('расчет', 'calculat'),
    ('маршрут', 'route'), ('портфел', 'portfolio'), ('ключ', 'key'),
)
_TEST = re.compile(r'(?:^|/)(?:[^/]*tests?|__tests__|specs?)/|(?:^|/)test_|(?:[._]spec|[._]test|tests?)\.\w+$', re.I)
_CONFIG = re.compile(r'(?:^|/)(?:Dockerfile|Makefile|APKBUILD|Kconfig|config-[^/]+|'
                     r'[^/]+\.(?:json|toml|ini|yaml|yml|conf|config|properties|props|csproj|xml))$', re.I)
_CALLER = re.compile(r'\b(?:callers?|calls|invokes|вызыва\w*|вызыв\w*)\b', re.I)


def plan(question):
    """Select up to six unique stems, prioritizing paths and program identifiers."""
    priorities = {}
    for match in _WORDS.finditer(question):
        raw = match.group()
        word = raw.casefold()
        if word in _STOP or len(word) < 2 or word.isdecimal():
            continue
        if not word.isascii():
            for prefix, alias in _ALIASES:
                if word.startswith(prefix):
                    word = alias
                    break
        identifier = any(c in raw for c in '_./:') or any(c.isupper() for c in raw[1:])
        priorities[word] = max(priorities.get(word, 0), 2 if identifier else int(word.isascii()))
    ordered = sorted(priorities, key=priorities.get, reverse=True)
    return tuple(ordered[:6]), len(ordered) > 6, bool(_CALLER.search(question))


def path_classifier():
    """Memoize repeated paths within this request only; never retain temporary checkout names."""
    @lru_cache(maxsize=4096)
    def classify(path):
        """Return normalized lexical path and candidate group, without opening the file."""
        folded = path.replace('\\', '/').casefold()
        group = 'matches'
        if _CONFIG.search(folded):
            group = 'configs'
        elif _TEST.search(folded):
            group = 'tests'
        return folded, group
    return classify


def lexical_score(node, path, terms):
    """Rank declarations above path and captured route matches. A score is not a probability."""
    label = str(node.get('label') or '').casefold()
    name = label.removesuffix('()').rsplit('.', 1)[-1]
    score = 0
    reason = 'path'
    for term in terms:
        if term == name or term == label:
            score += 100
            reason = 'name'
        elif term in label:
            score += 20
            if reason != 'name':
                reason = 'label'
        elif term in path:
            score += 4
    for fact in (node.get('entrypointFacts') or [])[:20]:
        if not isinstance(fact, dict):
            continue
        route = str(fact.get('route') or '').casefold()
        if route and any(term in route for term in terms):
            return score + 25, 'entrypoint'
    if not score:
        return 0, None
    if node.get('kind') in ('method', 'function', 'constructor') or label.endswith('()'):
        score += 3
    if not node.get('line'):
        score -= 2
    return score, reason
