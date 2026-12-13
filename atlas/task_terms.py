"""Deterministic query planning for local task search. No prompts or external requests."""
from functools import lru_cache
import re


_WORDS = re.compile(r'[\w]+(?:[./:-][\w]+)*')
_STOP = frozenset("""
a an and are as at by can calls call called do does for from get how in is it of on or return
returns show that the this to type what when where which who with find uses used locate
configured defined declared declaration definition signature whose returning attribute decorated annotated
function functions method methods file files class tests test code implementation configuration
в во к на от у о по при где когда из это как что чем кто какой какая какой какие каких который
метод метода методе функцию функция функции код класс класса как найти покажи определён
объявлен вызывается вызывают вызывает возвращает результат тип типа имя файл файле тесты
тестируют тестируется настраивается настроен объявлена определена сигнатура атрибут тест конфигурация конфигурации настройки работает для или есть и его ли за с со мне
""".split())
# Small bilingual navigation vocabulary. Keep identifiers intact and never infer an edge.
_ALIASES = (
    ('кэш', 'cache'), ('кеш', 'cache'), ('очеред', 'queue'), ('топик', 'topic'),
    ('кафк', 'kafka'), ('отмен', 'cancel'), ('обработчик', 'handler'),
    ('тайм-аут', 'timeout'), ('таймаут', 'timeout'), ('загруз', 'load'),
    ('сохран', 'save'), ('расчёт', 'calculat'), ('расчет', 'calculat'),
    ('маршрут', 'route'), ('портфел', 'portfolio'), ('ключ', 'key'),
)
_TEST = re.compile(r'(?:^|/)(?:[^/]*tests|test|__tests__|specs?)/|(?:^|/)test_|(?:[._]spec|[._]test|tests)\.\w+$', re.I)
_CONFIG = re.compile(r'(?:^|/)(?:Dockerfile|Makefile|APKBUILD|Kconfig|config-[^/]+|'
                     r'[^/]+\.(?:json|toml|ini|yaml|yml|conf|config|properties|props|csproj|xml))$', re.I)
_SINGLE_TEST = re.compile(r'[A-Za-z0-9]Test\.\w+$')
_LOCATE = re.compile(r'\b(?:return types?|returns?|declar\w+|defined|signature|возвраща\w+|объявлен\w*|определ[её]н\w*|сигнатур\w*)\b', re.I)
_DECLARATION_DETAIL = re.compile(r'\b(?:атрибут\w*|аннотаци\w*|attributes?|decorators?|annotations?|значение|value)\b', re.I)
_CONTEXT = re.compile(r'\b(?:tests?|config\w*|тест\w*|конфиг\w*|настро\w*|зависим\w*|dependenc\w*)\b', re.I)
_CALLER = re.compile(r'\b(?:callers?|calls|invokes|вызыва\w*|вызыв\w*)\b', re.I)


def member_parts(term):
    """Split qualified program names but keep filenames, routes and package paths searchable."""
    if '.' not in term or '/' in term or ':' in term:
        return term, None
    owner, _, member = term.rpartition('.')
    extensions = ('cs', 'js', 'ts', 'jsx', 'tsx', 'py', 'mjs', 'c', 'cpp', 'h', 'go', 'java', 'rs', 'sh', 'html', 'css', 'md')
    if member in extensions or _CONFIG.search(term):
        return term, None
    return member, owner.rsplit('.', 1)[-1]


def locate_only(question, terms, incoming):
    """Automatically use a smaller page only for a single declaration question."""
    if incoming:
        return False
    if len(terms) == 1 and _LOCATE.search(question) and not _CONTEXT.search(question):
        return True
    quoted = re.findall(r'[`]+([\w.]+)[`]+', question)
    return (len(quoted) == 1 and terms[0] == quoted[0].casefold()
            and bool(_DECLARATION_DETAIL.search(question)))


def plan(question):
    """Select up to six unique stems, prioritizing paths and program identifiers."""
    priorities = {}
    for match in _WORDS.finditer(question):
        raw = match.group()
        word = raw.casefold()
        quoted = match.start() > 0 and question[match.start() - 1] == chr(96)
        if not quoted and (word in _STOP or len(word) < 2 or word.isdecimal()):
            continue
        if not quoted and not word.isascii():
            for prefix, alias in _ALIASES:
                if word.startswith(prefix):
                    word = alias
                    break
        identifier = any(c in raw for c in '_./:') or any(c.isupper() for c in raw[1:])
        priorities[word] = max(priorities.get(word, 0), 3 if quoted else 2 if identifier else int(word.isascii()))
    if not priorities:
        # A capitalized API like Get may be the only meaningful word left after filtering.
        identifiers = [w for w in _WORDS.findall(question) if w.isascii() and w[0].isupper()]
        if identifiers:
            priorities[identifiers[-1].casefold()] = 1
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
        elif _TEST.search(folded) or _SINGLE_TEST.search(path):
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
        member, owner = member_parts(term)
        if owner and name == member:
            score += 100
            if owner in label or owner == path.rsplit('/', 1)[-1].rsplit('.', 1)[0]:
                score += 40
            reason = 'name'
        elif term == name or term == label:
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
