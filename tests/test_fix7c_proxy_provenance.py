from __future__ import annotations

from blastradius.extractors.nextjs_proxy import extract_app_router_proxy_rewrites
from blastradius.ts_parser import parse_ts_tree

_REL = "web/src/app/api/[...path]/route.ts"


def _rewrites(source: str) -> list[tuple[str, str]]:
    raw = source.encode("utf-8")
    tree = parse_ts_tree(_REL, raw)
    rewrites = extract_app_router_proxy_rewrites(tree.root_node, _REL, raw)
    return [(r.source, r.destination) for r in rewrites]


def test_onyx_props_params_local_and_new_url_helper() -> None:
    src = """
import { NextRequest } from "next/server";
const INTERNAL_URL = "http://127.0.0.1:8080";
async function handleRequest(request: NextRequest, path: string[]) {
  const backendUrl = new URL(`${INTERNAL_URL}/${path.join("/")}`);
  return fetch(backendUrl, { method: request.method });
}
export async function GET(
  request: NextRequest,
  props: { params: Promise<{ path: string[] }> }
) {
  const params = await props.params;
  return handleRequest(request, params.path);
}
"""
    assert _rewrites(src) == [("/api/:path*", "/:path*")]


def test_arrow_function_helper_proxy_provenance() -> None:
    src = """
const handleRequest = async (req: Request, pathSegments: string[]) => {
  return fetch(`http://backend/${pathSegments.join("/")}`);
};
export async function GET(
  req: Request,
  ctx: { params: Promise<{ path: string[] }> }
) {
  return handleRequest(req, (await ctx.params).path);
}
"""
    assert _rewrites(src) == [("/api/:path*", "/:path*")]


def test_proxy_provenance_negative_traps() -> None:
    traps = (
        """
async function handleRequest(req: Request, path: string[]) {
  return fetch(`http://backend/${path.join("/")}`);
}
export async function GET(req: Request, { other }: any) {
  return handleRequest(req, other.path);
}
""",
        """
async function handleRequest(req: Request, path: string[]) {
  return fetch(`http://backend/${path.join("/")}`);
}
export async function GET(req: Request, { params }: any) {
  return handleRequest(req, ["fixed"]);
}
""",
        """
async function handleRequest(first: string[], second: string[]) {
  return fetch(`http://backend/${second.join("/")}`);
}
export async function GET(req: Request, { params }: any) {
  return handleRequest(params.path, ["fixed"]);
}
""",
    )
    for trap in traps:
        assert _rewrites(trap) == []
