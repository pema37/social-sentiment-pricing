"""
The requested cost of a GraphQL Admin API request, by Shopify's published rules (a test helper).

Shopify refuses a query whose requested cost is over 1,000 points before it runs it
(shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits, "Single query limit": "A single
query may not exceed a cost of 1,000 points, regardless of plan limits. This limit is
enforced before a query is executed based on the query's requested cost."). The same page
gives the cost of a field by what it returns: scalar and enum 0, object 1, interface and
union the maximum of the possible selections, mutation 10, and a connection "Sized by
`first` and `last` arguments".

How a connection is sized, the page shows by its own figures. Its rate-limit calculator
lists what Shopify's API answered as the requested cost of three example queries:

    "50 orders"     orders(first: 50) { nodes { id name } }                            9
    "250 products   products(first: 250) { nodes { title                               90
     with variants"   variants(first: 20) { nodes { title } } } }
    "Order export"  orders(first: 250) { nodes { id name customer { id displayName }   376
                      lineItems(first: 100) { nodes { title quantity variant { id sku
                      product { id title } } } } fulfillments { id status
                      trackingInfo { number } } shippingAddress { city } } }

`2 + first x node` would give 52, 5,752 and 76,752. The calculator asks Shopify's API
(shopify.dev/admin-graphql-direct-proxy/<version>); asked the same way on 2026-12-11, for
version 2026-01 (the one that answers this app's 2025-10 requests),
products(first: n) { edges { node { id } } } cost 2 + m(n) with m(n) = max(1, floor(2 ln n))
for every n tried: 2, 3, 12, 13, 54, 55, 148, 149, 245 and 246 (m changes at 55 and 149),
and fetch_products' page of n products of 22 points each cost 2 + m(n) x 22 for n = 1, 8,
50, 100 and 250. So here

    connection = 2 + multiplier(first or last) x (the cost of one node) [+ its pageInfo]

with SHOPIFY_MULTIPLIER that m. LINEAR_MULTIPLIER (m(n) = n) is the other reading of "sized
by first", the one the docs' figures rule out.

"Shopify also reserves the right to set manual costs on fields" (the same page): a field in
MANUAL_COSTS costs what Shopify charged for it (productsCount: 10 on 2026-01, not 1).

Where the rules leave room, this errs high, never low: inline fragments and fragment spreads
add up (Shopify takes the largest), and every object costs 1, PageInfo and money (MoneyBag,
MoneyV2) included, which Shopify prices at 0 (2026-01: the old orders query of
fetch_product_sales_data cost 149, which comes out here as 276). A list of objects without
first/last costs what one object costs, as Shopify's 376 for the Order export shows
(fulfillments { trackingInfo { number } }: 2). Edges cost nothing of their own (Shopify:
products(first: 250) { edges { cursor } pageInfo { hasNextPage } } costs 2).

parse() is also a syntax check of the queries the code sends: a subset of GraphQL big enough
for them (operations, variables, fragments, inline fragments, arguments), strict otherwise.
"""

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field

# Shopify refuses a query that requests more (see above).
SINGLE_QUERY_MAX_COST = 1000

CONNECTION_COST = 2
OBJECT_COST = 1
MUTATION_COST = 10
PAGE_INFO_COST = 1  # Shopify: 0; an object by the published rule

# Fields whose cost Shopify sets by hand, as its calculator answered (2026-01, 2026-12-11):
# query CountProducts { productsCount { count precision } } costs 10.
MANUAL_COSTS = {"productsCount": 10}


def SHOPIFY_MULTIPLIER(size: int) -> int:  # an upper-case name: it is used as a constant
    """How many nodes Shopify charges for a connection of `size` (first/last), as measured."""
    return max(1, math.floor(2 * math.log(size))) if size > 0 else 1


def LINEAR_MULTIPLIER(size: int) -> int:
    """`size` nodes: the reading of "sized by first" that Shopify's own figures rule out."""
    return max(1, size)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Variable:
    name: str


@dataclass(frozen=True)
class EnumValue:
    name: str


@dataclass
class Field:
    name: str
    alias: str | None
    arguments: dict
    selections: list | None  # None: a leaf (scalar, enum, or a list of them)


@dataclass
class FragmentSpread:
    name: str


@dataclass
class InlineFragment:
    type_condition: str | None
    selections: list


@dataclass
class Operation:
    kind: str  # "query" or "mutation"
    name: str | None
    variables: dict  # name -> (type text, required)
    selections: list


@dataclass
class Document:
    operations: list[Operation] = field(default_factory=list)
    fragments: dict = field(default_factory=dict)  # name -> (type condition, selections)


class GraphQLSyntaxError(ValueError):
    """The text is not a GraphQL document this helper can read."""


_TOKEN = re.compile(
    r"""
      (?P<skip>[\s,﻿]+|\#[^\n\r]*)
    | (?P<spread>\.\.\.)
    | (?P<punct>[{}():\[\]!$=@|&])
    | (?P<string>"(?:[^"\\\n\r]|\\["\\/bfnrt]|\\u[0-9A-Fa-f]{4})*")
    | (?P<number>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)
    | (?P<name>[_A-Za-z][_0-9A-Za-z]*)
    """,
    re.VERBOSE,
)


def _tokens(text: str) -> list[tuple[str, str]]:
    tokens, position = [], 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if not match:
            raise GraphQLSyntaxError(f"unexpected character {text[position]!r} at {position}")
        position = match.end()
        if match.lastgroup != "skip":
            tokens.append((match.lastgroup, match.group()))
    return tokens


class _Parser:
    def __init__(self, text: str):
        self.tokens = _tokens(text)
        self.at = 0

    # -- token helpers --------------------------------------------------------
    def peek(self, offset: int = 0) -> tuple[str, str] | None:
        index = self.at + offset
        return self.tokens[index] if index < len(self.tokens) else None

    def take(self, kind: str | None = None, value: str | None = None) -> str:
        token = self.peek()
        if token is None or (kind and token[0] != kind) or (value is not None and token[1] != value):
            raise GraphQLSyntaxError(f"expected {value or kind}, found {token}")
        self.at += 1
        return token[1]

    def at_punct(self, value: str) -> bool:
        return self.peek() == ("punct", value)

    # -- grammar ----------------------------------------------------------------
    def document(self) -> Document:
        document = Document()
        while self.peek() is not None:
            if self.at_punct("{"):
                document.operations.append(Operation("query", None, {}, self.selection_set()))
                continue
            keyword = self.take("name")
            if keyword == "fragment":
                name = self.take("name")
                self.take("name", "on")
                type_condition = self.take("name")
                if name in document.fragments:
                    raise GraphQLSyntaxError(f"fragment {name} defined twice")
                document.fragments[name] = (type_condition, self.selection_set())
            elif keyword in ("query", "mutation"):
                name = self.take("name") if self.peek() and self.peek()[0] == "name" else None
                variables = self.variable_definitions() if self.at_punct("(") else {}
                if self.at_punct("@"):
                    raise GraphQLSyntaxError("directives are not supported here")
                document.operations.append(Operation(keyword, name, variables, self.selection_set()))
            else:
                raise GraphQLSyntaxError(f"unexpected definition {keyword!r}")
        if not document.operations:
            raise GraphQLSyntaxError("no operation")
        return document

    def variable_definitions(self) -> dict:
        self.take("punct", "(")
        variables = {}
        while not self.at_punct(")"):
            self.take("punct", "$")
            name = self.take("name")
            self.take("punct", ":")
            type_text = self.type_reference()
            if self.at_punct("="):
                self.take("punct", "=")
                self.value(constant=True)
            variables[name] = (type_text, type_text.endswith("!"))
        self.take("punct", ")")
        if not variables:
            raise GraphQLSyntaxError("empty variable definitions")
        return variables

    def type_reference(self) -> str:
        if self.at_punct("["):
            self.take("punct", "[")
            inner = self.type_reference()
            self.take("punct", "]")
            text = f"[{inner}]"
        else:
            text = self.take("name")
        if self.at_punct("!"):
            self.take("punct", "!")
            text += "!"
        return text

    def selection_set(self) -> list:
        self.take("punct", "{")
        selections = []
        while not self.at_punct("}"):
            selections.append(self.selection())
        self.take("punct", "}")
        if not selections:
            raise GraphQLSyntaxError("empty selection set")
        return selections

    def selection(self):
        if self.peek() == ("spread", "..."):
            self.take("spread")
            if self.peek() == ("name", "on"):
                self.take("name", "on")
                return InlineFragment(self.take("name"), self.selection_set())
            if self.at_punct("{"):
                return InlineFragment(None, self.selection_set())
            return FragmentSpread(self.take("name"))
        name = self.take("name")
        alias = None
        if self.at_punct(":"):
            self.take("punct", ":")
            alias, name = name, self.take("name")
        arguments = self.arguments() if self.at_punct("(") else {}
        if self.at_punct("@"):
            raise GraphQLSyntaxError("directives are not supported here")
        selections = self.selection_set() if self.at_punct("{") else None
        return Field(name, alias, arguments, selections)

    def arguments(self) -> dict:
        self.take("punct", "(")
        arguments = {}
        while not self.at_punct(")"):
            name = self.take("name")
            self.take("punct", ":")
            if name in arguments:
                raise GraphQLSyntaxError(f"argument {name} given twice")
            arguments[name] = self.value()
        self.take("punct", ")")
        if not arguments:
            raise GraphQLSyntaxError("empty arguments")
        return arguments

    def value(self, constant: bool = False):
        kind, text = self.peek() or (None, None)
        if (kind, text) == ("punct", "$"):
            if constant:
                raise GraphQLSyntaxError("a variable in a constant value")
            self.take("punct", "$")
            return Variable(self.take("name"))
        if kind == "number":
            self.take("number")
            return float(text) if any(c in text for c in ".eE") else int(text)
        if kind == "string":
            self.take("string")
            return _unquote(text)
        if kind == "name":
            self.take("name")
            return {"true": True, "false": False, "null": None}.get(text, EnumValue(text))
        if (kind, text) == ("punct", "["):
            self.take("punct", "[")
            items = []
            while not self.at_punct("]"):
                items.append(self.value(constant))
            self.take("punct", "]")
            return items
        if (kind, text) == ("punct", "{"):
            self.take("punct", "{")
            fields = {}
            while not self.at_punct("}"):
                name = self.take("name")
                self.take("punct", ":")
                fields[name] = self.value(constant)
            self.take("punct", "}")
            return fields
        raise GraphQLSyntaxError(f"expected a value, found {(kind, text)}")


def _unquote(token: str) -> str:
    return json.loads(token)  # a GraphQL string token is a JSON string (the forms _TOKEN accepts)


def parse(text: str) -> Document:
    """The document `text` holds; GraphQLSyntaxError if it is not one this helper can read."""
    return _Parser(text).document()


# ---------------------------------------------------------------------------
# Variables
# ---------------------------------------------------------------------------


def _used_variables(selections: list, fragments: dict, seen: set | None = None) -> set:
    seen = set() if seen is None else seen
    used: set = set()

    def in_value(value):
        if isinstance(value, Variable):
            used.add(value.name)
        elif isinstance(value, list):
            for item in value:
                in_value(item)
        elif isinstance(value, dict):
            for item in value.values():
                in_value(item)

    for selection in selections:
        if isinstance(selection, Field):
            for value in selection.arguments.values():
                in_value(value)
            if selection.selections:
                used |= _used_variables(selection.selections, fragments, seen)
        elif isinstance(selection, InlineFragment):
            used |= _used_variables(selection.selections, fragments, seen)
        elif isinstance(selection, FragmentSpread):
            if selection.name not in fragments:
                raise GraphQLSyntaxError(f"fragment {selection.name} is not defined")
            if selection.name not in seen:
                seen.add(selection.name)
                used |= _used_variables(fragments[selection.name][1], fragments, seen)
    return used


def check_request(query: str, variables: dict | None) -> Operation:
    """
    The request's one operation, after the checks Shopify's GraphQL server makes of it: every
    variable used is declared, every required one (Type!) is given a value other than null,
    every fragment spread is defined and every fragment used. AssertionError otherwise.
    """
    document = parse(query)
    assert len(document.operations) == 1, "one operation per request"
    operation = document.operations[0]
    used = _used_variables(operation.selections, document.fragments)
    undeclared = used - set(operation.variables)
    assert not undeclared, f"variables used but not declared: {sorted(undeclared)}"
    unused = set(operation.variables) - used
    assert not unused, f"variables declared but not used: {sorted(unused)}"
    variables = variables or {}
    missing = [name for name, (_, required) in operation.variables.items() if required and variables.get(name) is None]
    assert not missing, f"required variables without a value: {missing}"
    spread = _spread_fragments(operation.selections, document.fragments)
    assert spread == set(document.fragments), f"fragments defined but not used: {set(document.fragments) - spread}"
    return operation


def _spread_fragments(selections: list, fragments: dict, seen: set | None = None) -> set:
    seen = set() if seen is None else seen
    for selection in selections:
        if isinstance(selection, FragmentSpread) and selection.name not in seen:
            seen.add(selection.name)
            _spread_fragments(fragments[selection.name][1], fragments, seen)
        elif isinstance(selection, (Field, InlineFragment)) and selection.selections:
            _spread_fragments(selection.selections, fragments, seen)
    return seen


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


def requested_cost(
    query: str,
    variables: dict | None = None,
    *,
    multiplier: Callable[[int], int] = SHOPIFY_MULTIPLIER,
    page_info_cost: int = PAGE_INFO_COST,
) -> int:
    """
    The requested cost of the request's one operation (see the module docstring), with
    `variables` for arguments given as variables. A connection is a field with a `first` or
    `last` argument; its size is that argument's value (the larger, given both).
    """
    document = parse(query)
    assert len(document.operations) == 1, "one operation per request"
    operation = document.operations[0]
    context = _Context(document.fragments, variables or {}, multiplier, page_info_cost)
    if operation.kind == "mutation":
        return sum(MUTATION_COST + context.children(f.selections or []) for f in _fields(operation.selections))
    return context.children(operation.selections)


def _fields(selections: list) -> list:
    fields = [s for s in selections if isinstance(s, Field)]
    assert len(fields) == len(selections), "fragments at the top of a mutation are not supported here"
    return fields


@dataclass
class _Context:
    fragments: dict
    variables: dict
    multiplier: Callable[[int], int]
    page_info_cost: int

    def children(self, selections: list) -> int:
        """What a selection set adds to the object it selects on."""
        total = 0
        for selection in selections:
            if isinstance(selection, Field):
                total += self.field(selection)
            elif isinstance(selection, InlineFragment):
                total += self.children(selection.selections)  # summed: Shopify takes the largest
            else:
                total += self.children(self.fragments[selection.name][1])
        return total

    def field(self, item: Field) -> int:
        if item.name in MANUAL_COSTS:
            return MANUAL_COSTS[item.name] + self.children(item.selections or [])
        if item.selections is None:
            return 0  # scalar or enum
        size = self.size(item)
        if size is None:
            return OBJECT_COST + self.children(item.selections)
        return CONNECTION_COST + self.multiplier(size) * self.node(item.selections) + self.page_info(item.selections)

    def size(self, item: Field) -> int | None:
        sizes = []
        for name in ("first", "last"):
            if name in item.arguments:
                value = item.arguments[name]
                if isinstance(value, Variable):
                    assert value.name in self.variables, f"no value for ${value.name}"
                    value = self.variables[value.name]
                assert isinstance(value, int) and not isinstance(value, bool), f"{name}: {value!r}"
                sizes.append(value)
        return max(sizes) if sizes else None

    def node(self, connection_selections: list) -> int:
        """The cost of one node of a connection: what `nodes` and `edges { node }` select, summed."""
        total = 0
        for selection in self._flatten(connection_selections):
            if selection.name == "nodes":
                total += OBJECT_COST + self.children(selection.selections or [])
            elif selection.name == "edges":
                for edge_field in self._flatten(selection.selections or []):
                    if edge_field.name == "node":
                        total += OBJECT_COST + self.children(edge_field.selections or [])
                    else:
                        total += self.field(edge_field)  # cursor: 0
            elif selection.name != "pageInfo":
                raise AssertionError(f"a connection field this helper does not price: {selection.name}")
        return total

    def page_info(self, connection_selections: list) -> int:
        return sum(
            self.page_info_cost + self.children(s.selections or [])
            for s in self._flatten(connection_selections)
            if s.name == "pageInfo"
        )

    def _flatten(self, selections: list) -> list:
        fields = []
        for selection in selections:
            if isinstance(selection, Field):
                fields.append(selection)
            elif isinstance(selection, InlineFragment):
                fields.extend(self._flatten(selection.selections))
            else:
                fields.extend(self._flatten(self.fragments[selection.name][1]))
        return fields
