"""Captured GNU x86 disassembly text; no binary loading, decoding or execution."""
import re

from .models import DocumentError
from .text_source import BoundedTree, TextSource

_SECTION = re.compile(r'^Disassembly of section ([^:]{1,200}):$')
_FUNCTION = re.compile(r'^([0-9a-fA-F]{1,16}) <([^>]{1,500})>:$')
_INSTRUCTION = re.compile(r'^\s*([0-9a-fA-F]{1,16}):\s+(?:[0-9a-fA-F]{2}\s+)+([a-zA-Z][a-zA-Z0-9.]*)\s*(.*?)\s*$')
_DIRECT = re.compile(r'^(?:0x)?([0-9a-fA-F]{1,16})(?:\s+<([^>]+)>)?$')
_CALLS = {'call', 'callq'}
_JUMPS = {'jmp', 'jmpq'}
_RETURNS = {'ret', 'retq', 'retl', 'retn', 'ud2', 'hlt', 'int3'}
# Privilege transfers, far control flow and prefixes need full decoder context.
# Retain their text but stop lexical fallthrough rather than misrepresenting it.
_OPAQUE_TRANSFERS = {'iret', 'iretw', 'iretd', 'iretq', 'retf', 'retfq', 'lret', 'lretq',
    'sysret', 'sysretq', 'sysenter', 'sysexit', 'sysexitq', 'syscall', 'int', 'into',
    'ljmp', 'lcall', 'vmcall', 'vmmcall', 'xbegin', 'xabort', 'xend',
    'rep', 'repe', 'repz', 'repne', 'repnz', 'bnd', 'notrack', 'data16', 'addr32', 'lock', 'rex.w'}
_CONDITIONAL = {'ja', 'jae', 'jb', 'jbe', 'jc', 'jcxz', 'jecxz', 'jrcxz', 'je', 'jg', 'jge',
                'jl', 'jle', 'jna', 'jnae', 'jnb', 'jnbe', 'jnc', 'jne', 'jng', 'jnge', 'jnl',
                'jnle', 'jno', 'jnp', 'jns', 'jnz', 'jo', 'jp', 'jpe', 'jpo', 'js', 'jz',
                'loop', 'loope', 'loopne', 'loopz', 'loopnz'}
# These categories are immutable and shared; rebuilding unions for every
# instruction allocates temporary sets without adding any source evidence.
_BRANCHES = frozenset(_JUMPS | _CONDITIONAL)
_BLOCK_ENDS = _BRANCHES | _RETURNS | _OPAQUE_TRANSFERS
_TARGET_TRANSFERS = frozenset(_CALLS) | _BRANCHES
_NO_FALLTHROUGH = frozenset(_JUMPS | _RETURNS | _OPAQUE_TRANSFERS)


def _target(operand):
    """Only a literal numeric operand is direct; registers/memory remain unresolved."""
    value = _DIRECT.fullmatch(operand.split('#', 1)[0].split(';', 1)[0].strip())
    return (int(value[1], 16), value[2]) if value else (None, None)


class DisassemblyProvider:
    """Read x86 objdump -d listings with raw bytes in Intel or AT&T syntax."""
    id = 'document-disassembly'
    version = '1'
    capabilities = {'formats': ['.disasm', '.objdump'], 'tree': True, 'tables': False,
                    'references': True, 'executesContent': False, 'offlineCertified': False}

    @property
    def runtime_fingerprint(self):
        """Include host implementation bytes in immutable document revision identity."""
        from .providers import runtime_fingerprint
        return runtime_fingerprint([], __file__)

    def parse(self, path, options, context):
        """Parse captured UTF-8 text with common document byte/node/depth budgets."""
        source = TextSource(path, options)
        tree = BoundedTree(context.get('logicalPath', path.name), options)
        # Other instruction sets need different branch semantics; do not guess from mnemonics.
        if not re.search(r'file format (?:\S*(?:x86-64|i386)\S*)', source.text):
            raise DocumentError('FORMAT_UNSUPPORTED', 'Expected GNU x86 objdump text with a file-format header and raw instruction bytes.')
        functions, ignored = self._read(source)
        if not functions:
            raise DocumentError('FORMAT_UNSUPPORTED', 'No supported function/instruction listing found.')
        address_index = {}
        for function in functions:
            function['id'] = tree.add('section', parent_id=tree.root_id, label=function['name'],
                source_locator=source.lines(function['line'], function['line'] + 1),
                attributes={'disassemblyKind': 'function', 'address': hex(function['address']),
                            'section': function['section'], 'runtimeConfirmed': False})
            address_index.setdefault((function['section'], function['address']), []).append(function)
        unresolved = 0
        for function in functions:
            unresolved += self._function(function, source, tree, address_index)
        warnings = ['Static listing only: no binary verification, runtime trace, relocation recovery or indirect-target resolution.']
        if ignored:
            warnings.append(f'{ignored} unsupported nonempty listing lines retained only in the captured source; no instructions inferred.')
        if unresolved:
            warnings.append(f'{unresolved} control-transfer operands have no unique local literal target.')
        tree.warnings.extend(warnings)
        return tree.build({'status': 'partial', 'reason': 'bounded textual x86 disassembly pilot',
                           'functionCount': len(functions), 'unsupportedLines': ignored,
                           'unresolvedTransfers': unresolved, 'runtimeConfirmed': False})

    def _read(self, source):
        """Collect function-local ordered instructions; duplicate/nonmonotonic addresses fail closed."""
        functions, current, section, ignored, instructions = [], None, '', 0, 0
        for number, raw in enumerate(source.text.splitlines()):
            line = raw.strip()
            if not line:
                continue
            if len(raw) > 8192:
                raise DocumentError('TOKEN_LIMIT', 'Disassembly line exceeds 8192 characters.')
            matched = _SECTION.fullmatch(line)
            if matched:
                section, current = matched[1], None
                continue
            matched = _FUNCTION.fullmatch(line)
            if matched:
                current = {'address': int(matched[1], 16), 'name': matched[2], 'line': number,
                           'section': section, 'instructions': [], 'gap': False}
                functions.append(current)
                if len(functions) > 5000:
                    raise DocumentError('TOKEN_LIMIT', 'Disassembly exceeds 5000 function headers.')
                continue
            matched = _INSTRUCTION.fullmatch(raw)
            if matched and current is not None:
                address = int(matched[1], 16)
                previous = current['instructions']
                if (previous and address <= previous[-1]['address']) or (not previous and address != current['address']):
                    raise DocumentError('INVALID_DISASSEMBLY', 'Instruction addresses must start at their function header and increase.')
                previous.append({'address': address, 'mnemonic': matched[2].lower(), 'operand': matched[3], 'line': number, 'text': raw, 'gapBefore': current['gap']})
                current['gap'] = False
                instructions += 1
                if instructions > 50000:
                    raise DocumentError('TOKEN_LIMIT', 'Disassembly exceeds 50000 instructions.')
            elif current is not None:
                ignored += 1
                current['gap'] = True
        return [function for function in functions if function['instructions']], ignored

    def _function(self, function, source, tree, address_index):
        """Create lexical blocks and literal references without claiming execution or symbol recovery."""
        items = function['instructions']
        local_addresses = {item['address'] for item in items}
        leaders = {items[0]['address']}
        for position, item in enumerate(items):
            mnemonic = item['mnemonic']
            if item['gapBefore']:
                leaders.add(item['address'])
            if mnemonic in _BRANCHES:
                target, _ = _target(item['operand'])
                if target in local_addresses:
                    leaders.add(target)
            if mnemonic in _BLOCK_ENDS and position + 1 < len(items):
                leaders.add(items[position + 1]['address'])
        blocks, block, unresolved = {}, None, 0
        for item in items:
            if item['address'] in leaders:
                block = tree.add('section', parent_id=function['id'], label='Block ' + hex(item['address']),
                    source_locator=source.lines(item['line'], item['line'] + 1),
                    attributes={'disassemblyKind': 'basic-block', 'address': hex(item['address']), 'runtimeConfirmed': False})
                blocks[item['address']] = block
            item['block'] = block
            item['id'] = tree.add('code', parent_id=block,
                label=hex(item['address']) + ': ' + item['mnemonic'], text=item['text'],
                source_locator=source.lines(item['line'], item['line'] + 1),
                attributes={'disassemblyKind': 'instruction', 'address': hex(item['address']),
                            'mnemonic': item['mnemonic'], 'operand': item['operand'], 'runtimeConfirmed': False})
        for position, item in enumerate(items):
            mnemonic = item['mnemonic']
            if mnemonic in _OPAQUE_TRANSFERS:
                unresolved += 1
                tree.nodes[int(item['id'])]['attributes']['targetStatus'] = 'unresolved'
            if mnemonic in _TARGET_TRANSFERS:
                target, symbol = _target(item['operand'])
                candidates = address_index.get((function['section'], target), [])
                if mnemonic in _CALLS and len(candidates) == 1 and (symbol is None or symbol == candidates[0]['name']):
                    self._reference(tree, item['id'], candidates[0]['id'], 'direct-call', item)
                elif mnemonic in _BRANCHES and target in blocks:
                    self._reference(tree, item['block'], blocks[target], 'direct-branch', item)
                else:
                    unresolved += 1
                    tree.nodes[int(item['id'])]['attributes']['targetStatus'] = 'unresolved'
            if position + 1 < len(items) and mnemonic not in _NO_FALLTHROUGH:
                following = items[position + 1]
                if not following['gapBefore'] and following['block'] != item['block']:
                    self._reference(tree, item['block'], following['block'], 'lexical-fallthrough', item)
        return unresolved

    @staticmethod
    def _reference(tree, origin, target, kind, item):
        """Use document references, never source-code calls or runtime control-flow claims."""
        tree.edges.append({'source': origin, 'target': target, 'relation': 'references',
            'certainty': 'literal', 'referenceKind': kind, 'instructionAddress': hex(item['address']),
            'runtimeConfirmed': False})
