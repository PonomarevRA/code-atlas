"""Ограниченное дополнение общего Graphify-снимка полями и методами других языков."""
from collections import defaultdict
from copy import deepcopy
import hashlib
import importlib
from pathlib import Path

from .interface_source import text, walk, name_of
from .source_viewer import _source_path, _read_regular_file, SourceError
from .member_languages import CPP, LANGUAGES
from .member_schema import member_facts, member_id
from .member_declarations import declaration_name, field_declarations, field_record, method_parameters, declaration_modifiers, captured_comment, callable_initializer
from .member_access import member_accesses, DEFERRED
from .code_complexity import analyze_complexity
from .code_health import capture_health_facts
from .change_review_declaration import capture_review_declaration

MAX_FILES = 1200
MAX_BYTES = 32 * 1024 * 1024
MAX_NODES = 12000
MAX_EDGES = 32000
MAX_AST_NODES = 1500000
MAX_DATA_CHARS = 8 * 1024 * 1024
MAX_TOTAL_ENTRIES = 12000
VERSION = 'source-members-v1'


class MemberCapture:
    """Хранит бюджеты, индексы и редактируемые узлы одного прохода."""
    def __init__(self, graph, *, consume=False):
        """
        Индексирует узлы graph, сохраняя входные данные при consume=False.

        Существующие рёбра только читаются. При передаче владения можно
        дописывать новые элементы прямо в исходные списки.
        """
        nodes = graph.get('nodes', [])
        edges = graph.get('edges', [])
        self.nodes = nodes if consume else deepcopy(nodes)
        self.edges = edges if consume else list(edges)
        self.by_id = {n['id']: n for n in self.nodes}
        self.by_file = defaultdict(list)
        self.by_name = defaultdict(list)
        for node in self.nodes:
            filename = node.get('file') or node.get('source_file') or ''
            self.by_file[filename].append(node)
            self.by_name[(filename, name_of(node.get('label', '')).lstrip('#'))].append(node)
        self.owners = defaultdict(set)
        for edge in self.edges:
            if edge.get('relation') in {'method','field','property','contains','member'}: self.owners[edge.get('target')].add(edge.get('source'))
        self.seen_edges = {(e.get('source'), e.get('target'), e.get('relation')) for e in self.edges}
        self.added_nodes = self.added_edges = self.fields = self.methods = self.bytes = self.files = self.ast_nodes = 0
        self.data_chars = self.total_entries = 0
        self.truncated = False
        self.warnings = []
        self.languages = set()
        self.parser_adaptations = []
        self.digest = hashlib.sha256()

    def warn(self, message):
        """Записывает только bounded предупреждения о неполноте конкретного pass."""
        self.truncated = True
        if len(self.warnings) < 10:
            self.warnings.append(message[:250])

    def resolve(self, filename, ast, name, owner, kind, signature=''):
        """Повторно использует точный raw символ; недостающая декларация получает отдельный source ID."""
        candidates = [n for n in self.by_name[(filename, name.lstrip('#'))] if not str(n.get('label','')).endswith(Path(filename).suffix)
                      and ast.start_point.row + 1 <= (n.get('line') or 0) <= ast.end_point.row + 1
                      and (not owner or n['id'] != owner['id'] and (not self.owners[n['id']] or owner['id'] in self.owners[n['id']]))
                      and (kind != 'class' or '(' not in n.get('label','') and not n.get('label','').startswith('.'))
                      and (kind not in {'method','constructor'} or not n.get('_callable_class'))]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            self.warn(f'Ambiguous upstream member: {filename}:{name}')
        identifier = member_id(self.language.name, filename, owner['qualified'] if owner else '<module>', kind, name, signature)
        if identifier in self.by_id:
            return self.by_id[identifier]
        if self.added_nodes >= MAX_NODES:
            self.warn('Member node budget reached')
            return None
        node = {'id': identifier, 'label': name + ('()' if kind in {'method','constructor'} else ''), 'kind': kind,
                'file': filename, 'line': ast.start_point.row + 1, '_origin': 'source-members',
                **({'_callable': True} if kind in {'method','constructor'} else {})}
        self.nodes.append(node); self.by_id[identifier] = node; self.added_nodes += 1
        return node

    def edge(self, source, target, relation, filename, line):
        """Сохраняет оригинальные направления и relations; членство не становится вызовом."""
        key = source, target, relation
        if not source or not target or key in self.seen_edges:
            return
        if self.added_edges >= MAX_EDGES:
            self.warn('Member edge budget reached')
            return
        self.seen_edges.add(key); self.added_edges += 1
        self.edges.append({'source': source, 'target': target, 'relation': relation, 'confidence': 'EXTRACTED',
                           '_origin': 'source-members', 'source_file': filename, 'source_location': f'L{line}',
                           'evidence': {'kind': 'lexical-member-' + relation, 'sourceKind': 'snapshot-captured-source', 'file': filename, 'line': line, 'runtimeSelectionKnown': False}})

    def reserve_data(self, facts):
        """Global budgets also bound captured initializer payloads on pre-existing raw nodes."""
        data = facts.get('dataFacts') or {}
        entries = data.get('entries', [])
        chars = len(data.get('initializer', '')) + sum(len(e['key']) + len(e['value']) for e in entries)
        if self.data_chars + chars > MAX_DATA_CHARS or self.total_entries + len(entries) > MAX_TOTAL_ENTRIES:
            self.warn('Member initializer budget reached')
            facts.pop('dataFacts', None)
            facts.pop('staticData', None)
            facts['fieldFacts']['truncated'] = True
            return  # Declaration and access evidence still remain useful.
        self.data_chars += chars
        self.total_entries += len(entries)

    def _collect_declarations(self, root, language):
        """
        Отбирает объявления для связывания, сохраняя порядок внутри каждой группы.

        Args:
            root: Корень дерева файла. В бюджет входят все именованные узлы, включая ошибочные.
            language: Грамматика с наборами объявлений типов, методов и полей.
        Returns:
            Пара списков типов и членов. При превышении бюджета возвращает None,
            записывает предупреждение и оставляет остаток следующему файлу.
        """
        remaining = MAX_AST_NODES - self.ast_nodes
        member_types = language.methods | language.fields
        types, members = [], []
        count = 0
        for count, ast in enumerate(walk(root), start=1):
            if count > remaining:
                self.warn('Member AST budget reached')
                return None
            kind = ast.type
            if kind in language.classes and not ast.has_error:
                types.append(ast)
            if kind in member_types and not ast.has_error:
                members.append(ast)
        self.ast_nodes += count
        return types, members

    def capture_file(self, filename, language, source, *, trees=None, identity=None):
        """
        Дополняет граф объявлениями типов, их членами и обращениями к полям.

        Args:
            filename: Путь файла относительно корня проекта для сопоставления с графом.
            language: Описание грамматики и поддерживаемых объявлений.
            source: Исходные байты файла в UTF-8.
            trees: Необязательный кэш деревьев для повторного разбора тех же байтов.
            identity: Идентификатор проверенной версии файла, если он известен при чтении.
        Raises:
            ImportError: Недоступен Tree-sitter или модуль грамматики.
        """
        from tree_sitter import Language, Parser
        self.language = language
        module = importlib.import_module(language.module)
        from .parser_compat import compatible_tree
        parser = Parser(Language(getattr(module, language.language_function)()))
        if trees is None:
            tree, adaptation = compatible_tree(language.name, source, parser)
        else:
            tree, adaptation = trees.parse(filename, language.name, source,
                                           lambda: compatible_tree(language.name, source, parser),
                                           identity=identity, parser=parser)
        if adaptation is not None and len(self.parser_adaptations) < 256:
            self.parser_adaptations.append({'file': filename, **adaptation})
        declarations = self._collect_declarations(tree.root_node, language)
        if declarations is None:
            return
        types, members = declarations
        self.files += 1
        self.languages.add(language.name)
        if tree.root_node.has_error:
            self.warn(f'Partial {language.name} syntax: {filename}')
        source_hash = hashlib.sha256(source).hexdigest(); self.digest.update(filename.encode()); self.digest.update(source_hash.encode())
        class_asts = {}; method_asts = {}; classes = defaultdict(list); fields = {}; module_fields = {}; methods = []
        file_labels = {filename, Path(filename).name}
        file_nodes = [n for n in self.by_file[filename] if n.get('label') in file_labels or n.get('kind')=='file']
        module_id = file_nodes[0]['id'] if len(file_nodes)==1 else None
        def ancestry(ast, index):
            """Ближайшая lexical область исключает вложенные классы и локальные функции."""
            parent = ast.parent
            while parent:
                if parent.id in index:
                    return index[parent.id]
                parent = parent.parent
            return None
        # Типы нужны и для методов, объявленных до своего типа, например в Go.
        for ast in types:
            if language.name == 'rust' and ast.type == 'impl_item':
                continue
            name = declaration_name(ast, source)
            if not name:
                continue
            parent = ancestry(ast, class_asts)
            node = self.resolve(filename, ast, name, parent, 'class')
            if not node:
                continue
            qualified = parent['qualified'] + '.' + name if parent else name
            kind = 'class'
            if 'interface' in ast.type:
                kind = 'interface'
            elif 'struct' in ast.type:
                kind = 'struct'
            owner = {'id': node['id'], 'name': name, 'qualified': qualified, 'kind': kind, 'ast': ast}
            node.setdefault('_callable_class', True)
            class_asts[ast.id] = owner
            classes[name].append(owner)
        for ast in types:
            if language.name == 'rust' and ast.type == 'impl_item':
                type_name = text(ast.child_by_field_name('type'), source)
                matches = classes.get(type_name, [])
                if len(matches) == 1:
                    class_asts[ast.id] = matches[0]
        for ast in members:
            parent = ast.parent
            invalid_scope = False
            while parent:
                if parent.type in language.classes and parent.has_error:
                    invalid_scope = True
                    break
                parent = parent.parent
            if invalid_scope:
                continue  # A broken class must not turn its children into module members.
            if ast.type in language.methods:
                name = declaration_name(ast, source)
                if not name:
                    continue
                owner = ancestry(ast, class_asts)
                enclosing_method = ancestry(ast, method_asts)
                if enclosing_method and (not owner or enclosing_method['owner'] == owner):
                    continue  # Local functions keep their upstream nodes, without false class membership.
                if language.name == 'go' and ast.child_by_field_name('receiver'):
                    receiver_type = text(ast.child_by_field_name('receiver'), source).strip('()').split()[-1].lstrip('*')
                    matches = classes.get(receiver_type, []); owner = matches[0] if len(matches)==1 else None
                kind = 'constructor' if ast.type in {'constructor_declaration','compact_constructor_declaration','secondary_constructor','init_declaration'} or name in {'__init__','constructor'} else 'method'
                signature = method_parameters(ast, source)
                node = self.resolve(filename, ast, name, owner, kind, signature)
                if not node:
                    continue
                self.methods += 1
                node['complexity'] = analyze_complexity(ast, source, language.name,
                    source_kind='snapshot-captured-source', source_hash=source_hash)
                capture_health_facts(node, ast, source, language.name, filename=filename, source_hash=source_hash)
                node['memberFacts'] = member_facts(language.name, kind, name, owner['id'] if owner else module_id, declaration_modifiers(ast,source,language,owner), owner_kind=owner['kind'] if owner else 'module')
                node['callableFacts'] = {'kind': kind, 'modifiers': node['memberFacts']['modifiers'], 'declaringTypeId': owner['id'] if owner else None,
                                         'declaringType': owner['qualified'] if owner else filename, 'parameterList': signature[:600],
                                         'signature': (name + signature)[:600], 'sourceKind': 'snapshot-captured-source', 'sourceHash': source_hash,
                                         'controlFlowSupported': False, 'description': captured_comment(ast, source)}
                self.edge(owner['id'] if owner else module_id, node['id'], 'method', filename, ast.start_point.row+1)
                method = {'node': node, 'owner': owner, 'ast': ast}; methods.append(method); method_asts[ast.id] = method
            elif ast.type in language.fields:
                owner = ancestry(ast,class_asts); method = ancestry(ast,method_asts)
                parent = ast.parent
                deferred = False
                while parent and parent.type not in language.classes | language.methods:
                    if parent.type in DEFERRED:
                        deferred = True
                        break
                    parent = parent.parent
                if deferred:
                    continue
                for name, declaration, initializer, declared_type, static in field_declarations(ast,source,language,owner,method):
                    key = (owner['id'] if owner else None,name)
                    if key in fields:
                        continue
                    node = self.resolve(filename,declaration,name,owner,'field')
                    if not node:
                        continue
                    self.fields += 1
                    facts = field_record(name,ast,initializer,declared_type,static,source,filename,source_hash,language,owner)
                    facts['memberFacts']['ownerNodeId'] = owner['id'] if owner else module_id
                    self.reserve_data(facts)
                    node.update(facts); fields[key] = node['id']
                    binding = self.capture_callable_binding(node, initializer, name, owner, language, source, source_hash, ast)
                    if binding:
                        scope = owner['qualified'] if owner else '<module>'
                        identity = member_id(language.name, filename, scope, 'function-binding', name)
                        capture_review_declaration(node, declaration, source, filename, source_hash, identity)
                        methods.append(binding)
                        method_asts[binding['ast'].id] = binding
                    if not owner: module_fields[name] = node['id']
                    self.edge(owner['id'] if owner else module_id,node['id'],'field',filename,ast.start_point.row+1)
        # Метод может читать поле, объявленное ниже по тексту.
        for method in methods:
            for target, relation, line in member_accesses(method['ast'],source,language,method['owner'],fields,module_fields,classes,language.classes|language.methods):
                self.edge(method['node']['id'],target,relation,filename,line)

    def capture_callable_binding(self, node, initializer, name, owner, language, source, source_hash, declaration):
        """Keep a function field's original ID/data while exposing its callable body to the common provider."""
        function = callable_initializer(initializer)
        if function is None:
            return
        signature = method_parameters(function, source)
        node['_callable'] = True
        node['callableFacts'] = {'kind':'method', 'functionValued':True,
                                 'declaringTypeId':owner['id'] if owner else None,
                                 'declaringType':owner['qualified'] if owner else node['file'],
                                 'parameterList':signature[:600], 'signature':(name + signature)[:600],
                                 'sourceKind':'snapshot-captured-source', 'sourceHash':source_hash,
                                 'controlFlowSupported':False, 'description':captured_comment(declaration, source)}
        node['complexity'] = analyze_complexity(function, source, language.name,
                                               source_kind='snapshot-captured-source', source_hash=source_hash)
        self.methods += 1
        self.edge(node['memberFacts'].get('ownerNodeId'), node['id'], 'method', node['file'], declaration.start_point.row + 1)
        return {'node':node, 'owner':owner, 'ast':function}


def enrich_member_graph(graph, root, *, chunk_max_files=32, consume=False, trees=None):
    """
    Возвращает граф с полями и методами зарегистрированных файлов под root.

    При consume=True вызывающая сторона передаёт исключительное владение graph.
    По умолчанию входные данные сохраняются. chunk_max_files задаёт размер
    пакета целых файлов. Каталог владельцев, накопленные факты и общие
    ограничения действуют весь проход, поэтому смена размера пакета
    не меняет идентификаторы и полноту снимка. trees может переиспользовать
    синтаксическое дерево для той же последовательности байтов.
    """
    from .enrichment_chunks import file_batches
    capture = MemberCapture(graph, consume=consume)
    parsers_missing = set()
    metadata = graph.get('metadata', {})
    retry_headers = {record['path'] for record in (metadata.get('analysisDiagnostics') or {}).get('issues', [])
                     if record.get('code') == 'PARSE_ERROR' and Path(record['path']).suffix.lower() == '.h'}
    retry_headers.update(record['path'] for record in (metadata.get('parserAdaptations') or {}).get('files', [])
                         if record.get('language') == 'cpp' and Path(record['path']).suffix.lower() == '.h')
    files = sorted(filename for filename in capture.by_file
                   if Path(filename).suffix.lower() in LANGUAGES or filename in retry_headers)
    if len(files)>MAX_FILES: capture.warn('Member file budget reached')
    chunk_count, exhausted = 0, False
    for batch in file_batches(files[:MAX_FILES], chunk_max_files):
        if exhausted:
            break
        chunk_count += 1
        for filename in batch:
            language = CPP if filename in retry_headers else LANGUAGES[Path(filename).suffix.lower()]
            if language.module in parsers_missing:
                continue
            try:
                source_root, relative = _source_path(Path(root), {'file': filename})
                identity = None
                if trees is None:
                    source = _read_regular_file(source_root, relative)
                else:
                    source, identity = trees.source(source_root, relative, filename, language.name)
                if filename in retry_headers:
                    from .parser_compat import is_v8_cpp_header
                    if not is_v8_cpp_header(source):
                        continue
                source.decode('utf-8-sig')
                if capture.bytes + len(source)>MAX_BYTES:
                    capture.warn('Member byte budget reached')
                    exhausted = True
                    break
                capture.bytes += len(source)
                capture.capture_file(filename, language, source, trees=trees, identity=identity)
            except (ImportError, AttributeError):
                parsers_missing.add(language.module)
                capture.warn(f'Member grammar unavailable: {language.name}')
            except (SourceError,OSError,UnicodeError) as error:
                capture.warn(f'Member source unavailable: {filename}: {type(error).__name__}')
    if not consume:
        metadata = dict(metadata)
    metadata['memberGraph'] = {'version':VERSION,'sourceKind':'snapshot-captured-source',
        'languages':sorted(capture.languages),'files':capture.files,'bytes':capture.bytes,'astNodes':capture.ast_nodes,
        'fields':capture.fields,'methods':capture.methods,'addedNodes':capture.added_nodes,'addedEdges':capture.added_edges,
        'sourceFingerprint':capture.digest.hexdigest(),'truncated':capture.truncated,'warnings':capture.warnings,
        'parserAdaptations':capture.parser_adaptations,
        'executionScope':'file-chunks','chunkCount':chunk_count,'chunkMaxFiles':chunk_max_files,
        'limits':{'maxFiles':MAX_FILES,'maxBytes':MAX_BYTES,'maxNodes':MAX_NODES,'maxEdges':MAX_EDGES,'maxAstNodes':MAX_AST_NODES,'maxDataChars':MAX_DATA_CHARS,'maxEntries':MAX_TOTAL_ENTRIES},
        'warning':'Lexical members only. Private members are included. Unknown receivers, inherited/dynamic binding and runtime values are not inferred.'}
    return {**graph,'nodes':capture.nodes,'edges':capture.edges,'metadata':metadata}
