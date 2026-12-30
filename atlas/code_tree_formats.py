"""Source admission shared by Code Tree streams and disposable checkout copies.

Keep the list explicit. Universal inference is not permission to copy arbitrary
data, keys or logs into the sandbox. Project frames must precede their sources.
"""

import codecs
from pathlib import Path
import re

_SUFFIXES = frozenset("""
c h cc cpp c++ cxx hpp hxx hh inc m mm metal cs fs fsx vb java kt kts scala groovy dart
go rs swift py pyi rb php pl pm lua luau erl hrl ex exs jl r gd bas vba pas dpr
clj cljs cljc scm rkt rktl lisp ss sld sls lsp cl el
js jsx mjs cjs ts tsx mts cts vue svelte css scss html htm sh bash zsh ps1 psm1 tf hcl
sql graphql gql abap bsl os 1c 1cq 1cquery sdbl
asm s nasm masm ll llvm il cil ilasm wat wast mlir dasm jit jitasm jitdisasm
zig nim v vh sv svh vhd vhdl ino pde pio dts dtsi overlay ioc kicad_sch kicad_pcb step stp scad
lean agda idr rt antt rattle sol vy vyi move cairo tact fc func abi evm bin-runtime
tex latex ltx sty cls bib typ adoc asciidoc asc rst rest org md markdown mdx
yaml yml toml xml xslt xsl xpath xq xquery xqm xql ant g4 y yy yacc l lex flex peg peggy pegjs lark ebnf
liquid jinja jinja2 j2 hbs handlebars twig mustache tpl gotmpl helm regex regexp
csproj fsproj vbproj vcxproj props targets proj cmake gradle sln
""".split())
_NAMES = frozenset({'CMakeLists.txt', 'tsconfig.json', 'compile_commands.json', 'platformio.ini',
                    'APKBUILD', 'sdkconfig', 'sdkconfig.defaults'})
_COMPOUND = ('.jit.txt', '.abi.json', '.evm.hex')
# ESP-IDF allows target-specific defaults. Do not admit arbitrary sidecars.
_EXCLUDED_TARGETS = frozenset('env key pem p12 pfx crt cer asc json txt log'.split())
_PROBE_BYTES = 256
_SHEBANG = re.compile(r'#![ \t]*(?:/usr/bin/env[ \t]+)?([^ \t\r\n]+)')


def project_frame(path: str) -> bool:
    """Match Code Tree project_provider before sending any affected sources."""
    name = path.rsplit('/', 1)[-1]
    return (name == 'CMakeLists.txt' or name.endswith(('.cmake', '.csproj', '.vcxproj', '.props',
                                                     '.targets', '.gradle', '.gradle.kts'))
            or (name.startswith('tsconfig') and name.endswith('.json')))


def is_source(path: Path) -> bool:
    """Select a candidate by relative path. Check ambiguous names again on the fenced bytes."""
    name = path.name
    if name.startswith('sdkconfig.defaults.'):
        target = name.removeprefix('sdkconfig.defaults.')
        return bool(re.fullmatch(r'[\w-]+', target, re.ASCII)) and target.lower() not in _EXCLUDED_TARGETS
    if name == 'NOTES.txt':
        return path.parent.name == 'templates'
    return (path.suffix.lower()[1:] in _SUFFIXES or name in _NAMES
            or name.endswith(_COMPOUND) or needs_probe(path) or project_frame(name))


def needs_probe(path: Path) -> bool:
    """These extensions also identify unrelated templates, keys or unsupported binary layouts."""
    return path.name.endswith(('.in', '.blend')) or path.suffix.lower() == '.asc'


def source_encoding(data: bytes) -> str:
    """Recognize the BOMs decoded by the native stream, testing UTF-32 first."""
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return 'utf-32'
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return 'utf-16'
    return 'utf-8'


def _shell_template(data: bytes) -> bool:
    """Require the directory probe and full stream to agree about the interpreter."""
    encoding = source_encoding(data)
    decoder = codecs.getincrementaldecoder(encoding)()
    try:
        # Look one complete character past the probe, including for UTF-32.
        # Otherwise a long "#! ... /bin/shx" can be cut at "/bin/sh".
        prefix = decoder.decode(data[:_PROBE_BYTES + 4])
    except UnicodeDecodeError:
        return False
    match = _SHEBANG.match(prefix, 1 if prefix.startswith('\ufeff') else 0)
    if not match or match[1].rsplit('/', 1)[-1] not in ('sh', 'ash', 'bash'):
        return False
    # Encoding the matched prefix counts the BOM and any wide characters.
    return len(prefix[:match.end(1)].encode(encoding)) <= _PROBE_BYTES


def accepts_content(path: Path, data: bytes) -> bool:
    """Disambiguate templates, AsciiDoc and uncompressed Blender projects without reopening a path."""
    name = path.name
    if name.endswith('.in') and not name.endswith(('.sh.in', '.bash.in')):
        return _shell_template(data)
    if name.endswith('.blend'):
        return bool(re.match(rb'BLENDER(?:-v[0-9]{3}|17-01v[0-9]{4})', data))
    if path.suffix.lower() == '.asc':
        # ASCII armor can contain a private key, even after a preamble or a BOM.
        return b'-----BEGIN ' not in data.replace(b'\0', b'')
    return True
