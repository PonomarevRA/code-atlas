# Export an already analysed local program as Atlas Ghidra v1 JSON.
#@category Atlas
#@runtime Jython

import json
from ghidra.app.decompiler import DecompInterface
from ghidra.framework import Application
from java.lang import Long


def address(point):
    """Keep offsets unsigned even for images above the signed 64-bit boundary."""
    if point is None or point.getAddressSpace() != currentProgram.getImageBase().getAddressSpace():
        return None
    return "0x" + Long.toHexString(point.getOffset())


def span(first, last):
    """Convert Ghidra's inclusive endpoint to an exclusive upper bound."""
    return [address(first), address(last.next())]


def append_limited(rows, row, limit):
    """Never silently drop instructions or addresses from an exported function."""
    if len(rows) >= limit:
        raise ValueError("function-limit")
    rows.append(row)


def collect_listing(function, row):
    """Keep instruction references separate from indirect control flow."""
    listing = row["listing"] = []
    calls = row["calls"] = []
    for ins in currentProgram.getListing().getInstructions(function.getBody(), True):
        monitor.checkCancelled()
        at = address(ins.getAddress())
        append_limited(listing, {"address": at, "text": str(ins)}, 32768)
        flow = ins.getFlowType()
        if flow.isCall():
            indirect = flow.isComputed()
            edges = ins.getFlows()
            target = address(edges[0]) if not indirect and len(edges) == 1 else None
            append_limited(calls, {"address": at, "kind": "indirect" if indirect else "direct",
                                   "target": target}, 8192)


def collect_high(decompiler, function, row):
    """Preserve available metadata if decompilation times out or fails."""
    result = decompiler.decompileFunction(function, 20, monitor)
    if not result.decompileCompleted():
        row["error"] = "timeout" if result.isTimedOut() else "decompile-failed"
        return
    row["pseudocode"] = unicode(result.getDecompiledFunction().getC())
    high = result.getHighFunction()
    blocks = row["blocks"] = []
    for block in high.getBasicBlocks():
        outgoing = [address(block.getOut(i).getStart()) for i in range(block.getOutSize())]
        append_limited(blocks, {"range": span(block.getStart(), block.getStop()), "successors": outgoing}, 4096)
    pcode = row["pcode"] = []
    for op in high.getPcodeOps():
        append_limited(pcode, {"address": address(op.getSeqnum().getTarget()), "text": str(op)}, 32768)
    tokens = row["tokens"] = []
    stack = [result.getCCodeMarkup()]
    while stack:
        node = stack.pop()
        if node.numChildren():
            for i in reversed(range(node.numChildren())):
                stack.append(node.Child(i))
        else:
            append_limited(tokens, {"text": unicode(node), "address": address(node.getMinAddress())}, 32768)


def export_program(decompiler):
    """Limit total output and allow selection of specific functions before export."""
    base = currentProgram.getImageBase()
    if base.getAddressSpace().getAddressableUnitSize() != 1:
        raise ValueError("Atlas v1 requires byte-addressed images")
    symbols = currentProgram.getSymbolTable()
    doc = dict(schema="atlas-ghidra-v1", imageSha256=str(currentProgram.getExecutableSHA256()),
               language=str(currentProgram.getLanguageID()), compilerSpec=str(currentProgram.getCompilerSpec().getCompilerSpecID()),
               ghidraVersion=str(Application.getApplicationVersion()), imageBase=address(base),
               sliceId="0", addressSpace=str(base.getAddressSpace().getName()),
               analysis="current program analysis, default decompiler settings, timeout=20s",
               functions=[], imports=[], truncated=False)
    if len(doc["imageSha256"]) != 64:
        raise ValueError("Original image SHA-256 unavailable")
    budget = 8 * 1024 * 1024 - len(json.dumps(doc)) - 256
    for symbol in symbols.getExternalSymbols():
        name = unicode(symbol.getName(True))
        if len(doc["imports"]) >= 4096 or len(name) > 512:
            doc["truncated"] = True
            break
        budget -= len(json.dumps(name)) + 2
        if budget < 0:
            doc["truncated"] = True
            break
        doc["imports"].append(name)
    for function in currentProgram.getFunctionManager().getFunctions(True):
        monitor.checkCancelled()
        pc = function.getEntryPoint()
        if currentSelection and not currentSelection.isEmpty() and not currentSelection.contains(pc):
            continue
        if address(pc) is None:
            doc["truncated"] = True
            continue
        if len(doc["functions"]) >= 4096:
            doc["truncated"] = True
            break
        row = dict(entry=address(pc), name=unicode(function.getName(True)),
                   exported=bool(symbols.isExternalEntryPoint(pc)), ranges=[])
        try:
            for region in function.getBody().getAddressRanges():
                append_limited(row["ranges"], span(region.getMinAddress(), region.getMaxAddress()), 128)
            collect_listing(function, row)
            collect_high(decompiler, function, row)
        except Exception:
            monitor.checkCancelled()
            row["error"] = "function-export-incomplete"
        budget -= len(json.dumps(row)) + 2
        if budget < 0:
            doc["truncated"] = True
            break
        doc["functions"].append(row)
    return doc


def main():
    """Never open a project, start analysis or run the inspected program."""
    output = askFile("Save Atlas JSON to a new file", "Save")
    decompiler = DecompInterface()
    try:
        if not decompiler.openProgram(currentProgram):
            raise ValueError("Cannot initialize decompiler")
        doc = export_program(decompiler)
        if not output.createNewFile():
            raise ValueError("Choose an unused path")
        with open(output.getAbsolutePath(), "w") as stream:
            json.dump(doc, stream)
        println("Exported %d functions, truncated=%s" % (len(doc["functions"]), doc["truncated"]))
    finally:
        decompiler.dispose()


main()
