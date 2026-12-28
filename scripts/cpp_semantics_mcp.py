"""Collect bounded C++ evidence from one published Atlas checkout using MCP."""

import json
from pathlib import Path
import sys


def require(condition, reason):
    """Reject an incomplete measurement even when Python assertions are disabled."""
    if not condition:
        raise ValueError(reason)


def pick(item, *keys):
    """Copy required fields and fail on schema drift instead of inserting zeros."""
    return {key: item[key] for key in keys}


def select_node(nodes, position):
    """Use file, definition line and label to distinguish overloads and constructors."""
    matches = []
    for node in nodes:
        if node["file"] == position["file"] and node["line"] == position["definition"]:
            if node["label"].lstrip(".") == position["name"] + "()":
                matches.append(node)
    require(len(matches) == 1, f"Missing or ambiguous definition: {position}")
    return matches[0]["id"]


def description(pages):
    """Reassemble the measured fields from contiguous MCP detail pages."""
    head = pages[0]
    if "projection" not in head:
        require(len(pages) == 1, "Unexpected pages")
        return head
    result = dict(head, events=[], methodFlow={})
    offset = 0
    total = head["projection"]["totalDetails"]
    for page in pages:
        meta = page["projection"]
        require(meta["offset"] == offset and meta["totalDetails"] == total, "Gap in MCP projection")
        require(page["nodeId"] == head["nodeId"] and page["sourceHash"] == head["sourceHash"],
                "Different declaration in projection")
        for row in page["details"]:
            offset += 1
            path = row["path"]
            if path[0] == "events":
                require(path == ["events", len(result["events"])], "Incomplete event row")
                result["events"].append(row["value"])
            elif path in (["methodFlow", "status"], ["methodFlow", "truncated"]):
                result["methodFlow"][path[1]] = row["value"]
            elif path in (["calls"], ["analyzerVersion"], ["eventsTruncated"], ["unresolved"]):
                result[path[0]] = row["value"]
    require(offset == total and not meta["detailsRemaining"], "Unfinished projection")
    return result


def site_evidence(data, position, digest):
    """Keep the exact call span and every graph candidate on the labelled source line."""
    provenance = data["sourceProvenance"]
    require(provenance["status"] == "match" and data["sourceHash"] == digest
            and provenance["currentSourceHash"] == provenance["capturedSourceHash"] == digest,
            "Stale source for " + position["file"])
    require(data["file"] == position["file"] and data["line"] == position["definition"],
            "Wrong declaration")
    require(not data["eventsTruncated"] and not data["methodFlow"]["truncated"]
            and not data["truncation"]["outgoing"] and not data["truncation"]["events"],
            "Incomplete flow or outgoing calls")
    events = []
    for event in data["events"]:
        if event["line"] == position["line"] and event["column"] == position["column"]:
            events.append(pick(event, "kind", "line", "column", "endLine", "endColumn",
                               "sourceExpression", "targetNodeIds", "confidence"))
    edges = []
    for edge in data["calls"]["outgoing"]:
        if edge["sourceLine"] == position["line"] and edge["relation"] == "calls":
            require(edge["source"] == data["nodeId"], "Unexpected caller")
            edges.append(pick(edge, "sourceLine", "target", "targetLabel", "confidence"))
    row = pick(data, "nodeId", "sourceStatus", "analyzerVersion")
    if data["sourceStatus"] != "parsed":
        row["reasons"] = data["unresolved"]
    return dict(row, flow=data["methodFlow"]["status"], eventCount=len(data["events"]),
                events=events, edges=edges)


def project(corpus, raw):
    """Check identity and completeness before discarding unlabelled MCP details."""
    health, working, coverage = raw["health"], raw["working"], raw["coverage"]
    snapshot = raw["project"]["snapshotId"]
    session = health["checkoutSessionId"]
    for answer in [health, working, coverage, *raw["files"]]:
        require(answer["snapshotId"] == snapshot and answer["checkoutSessionId"] == session, "Mixed maps")
        require(not answer.get("truncated"), "Incomplete inventory")
    require(health["sourceHashes"] == corpus["sha256"], "Snapshot differs from corpus")
    require(health["sourceMode"] == "snapshot" and working["sourceMode"] == "working-tree", "Health mode")
    cpp = {path: sha for path, sha in corpus["sha256"].items() if path.endswith(".cpp")}
    require(working["sourceHashes"] == cpp, "Working tree differs from corpus")
    require(not any(coverage["truncation"].values()), "Truncated test inventory")
    nodes = [node for answer in raw["files"] for node in answer["nodes"]]
    selected = set()
    rows = []
    for position, pages in zip(corpus["positions"], raw["descriptions"], strict=True):
        for page in pages:
            require(page["snapshotId"] == snapshot and page["checkoutSessionId"] == session, "Mixed maps")
        data = description(pages)
        require(data["nodeId"] == select_node(nodes, position), "Description of different node")
        row = site_evidence(data, position, corpus["sha256"][position["file"]])
        selected.add(row["nodeId"])
        selected.update(edge["target"] for edge in row["edges"])
        for event in row["events"]:
            selected.update(event["targetNodeIds"])
        rows.append(row)
    lookup = {}
    for node in nodes:
        if node["id"] in selected:
            lookup[node["id"]] = pick(node, "file", "line", "label")
    return dict(project=pick(raw["project"], "snapshotId", "nodeCount", "edgeCount", "sourceFileCount",
                             "processedFileCount", "analysisStatus"),
                sha256=health["sourceHashes"], nodes=lookup, rows=rows,
                snapshotHealth=health["summary"]["readability"], workingHealth=working["fileAnalysis"],
                coverage=coverage["summary"], analysisId=coverage["analysisId"])


async def collect(corpus, session_id, snapshot_id, port):
    """Read an existing caller-owned checkout through the local Atlas stdio client."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, cwd=Path(__file__).resolve().parents[1],
                                   args=["-m", "atlas.agent_mcp", "--port", str(port)])
    pin = dict(sessionId=session_id, snapshotId=snapshot_id)
    async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
        await client.initialize()

        async def call(tool, **args):
            """Keep MCP errors distinct from empty successful responses."""
            answer = await client.call_tool(tool, args)
            # One read-only retry with the same snapshot, node and cursor. Surface
            # the first failure even if the second attempt eventually succeeds.
            if answer.isError and tool == "describe_checkout_node":
                print(f"Retrying {args['nodeId']}: {str(answer.content)[:250]}", file=sys.stderr)
                answer = await client.call_tool(tool, args)
            if answer.isError:
                raise ValueError(f"{tool}: {str(answer.content)[:250]}")
            return answer.structuredContent or json.loads(answer.content[0].text)

        state = await call("get_checkout_map", sessionId=session_id)
        require(state["project"]["snapshotId"] == snapshot_id and state["mapState"] == "ready", "Map not ready")
        paths = list(corpus["sha256"])
        files = []
        for path in paths:
            files.append(await call("search_checkout_nodes", **pin, query=path, limit=120, compact=True))
        nodes = [node for answer in files for node in answer["nodes"]]
        descriptions = []
        for position in corpus["positions"]:
            node = select_node(nodes, position)
            pages = []
            cursor = None
            while True:
                page = await call("describe_checkout_node", **pin, nodeId=node, limit=40, cursor=cursor)
                pages.append(page)
                cursor = page.get("projection", {}).get("nextCursor")
                if not cursor:
                    break
                require(len(pages) < 50, "Description page budget exhausted")
            descriptions.append(pages)
        options = dict(**pin, maxMethods=120, summaryOnly=True)
        health = await call("get_checkout_code_health", **options, files=paths, sourceMode="snapshot")
        sources = [path for path in paths if path.endswith(".cpp")]
        working = await call("get_checkout_code_health", **options, files=sources, sourceMode="working-tree")
        coverage = await call("get_checkout_test_coverage", **pin, section="summary")
    raw = dict(project=state["project"], files=files, descriptions=descriptions, health=health,
               working=working, coverage=coverage)
    return project(corpus, raw)
