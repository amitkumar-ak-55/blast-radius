"""Modular framework and static analysis extractors for BlastRadius."""

from __future__ import annotations

from blastradius.extractors.models import (
    AttrAccessRef,
    BlindSpot,
    ComponentPropSpec,
    DependsRef,
    FactoryReturn,
    HttpClientCall,
    HttpClientDef,
    JsxPropRef,
    MockRef,
    NextRewrite,
    PydanticFieldInfo,
    PydanticModelInfo,
    RouteDeclaration,
    RouterInit,
    RouterMount,
)

__all__ = [
    "AttrAccessRef",
    "BlindSpot",
    "ComponentPropSpec",
    "DependsRef",
    "FactoryReturn",
    "HttpClientCall",
    "HttpClientDef",
    "JsxPropRef",
    "MockRef",
    "NextRewrite",
    "PydanticFieldInfo",
    "PydanticModelInfo",
    "RouteDeclaration",
    "RouterInit",
    "RouterMount",
]
