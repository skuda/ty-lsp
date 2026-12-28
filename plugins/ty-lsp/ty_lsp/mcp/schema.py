from typing import Literal, NotRequired, TypedDict


class Property(TypedDict):
    type: Literal['string', 'integer']
    description: str
    minimum: NotRequired[int]


class InputSchema(TypedDict):
    type: Literal['object']
    properties: dict[str, Property]
    required: list[str]
    additionalProperties: bool


class Annotations(TypedDict):
    title: str
    readOnlyHint: bool
    destructiveHint: bool
    idempotentHint: bool
    openWorldHint: bool


class Tool(TypedDict):
    name: str
    title: str
    description: str
    inputSchema: InputSchema
    annotations: Annotations


SYMBOL: dict[str, Property] = {
    'symbol': {
        'type': 'string',
        'description': 'A Python name. Qualify it when it is common: Store.load, package.module.Store.',
    },
    'file': {
        'type': 'string',
        'description': 'The file that defines the symbol or, with line, uses it. Absolute, or '
        'relative to the workspace root.',
    },
    'line': {'type': 'integer', 'minimum': 1, 'description': 'A line of file that has the symbol (first line: 1).'},
    'column': {
        'type': 'integer',
        'minimum': 1,
        'description': 'A column of line in the name, for a line that has the '
        'name for more than one symbol (first column: 1).',
    },
}
LIMIT: dict[str, Property] = {
    'limit': {'type': 'integer', 'minimum': 1, 'description': 'The most results to list (default 100).'}
}


def tool(name: str, title: str, description: str, properties: dict[str, Property], required: list[str]) -> Tool:
    return {
        'name': name,
        'title': title,
        'description': description,
        'inputSchema': {
            'type': 'object',
            'properties': properties,
            'required': required,
            'additionalProperties': False,
        },
        'annotations': {
            'title': title,
            'readOnlyHint': True,
            'destructiveHint': False,
            'idempotentHint': True,
            'openWorldHint': False,
        },
    }


TOOLS = [
    tool(
        'callers',
        'Callers',
        'List the calls of a Python function, method or class, each with the function that '
        'makes the call. Resolved by type: a call of another method with the same name is not listed, and a call '
        'through a value without a known type can be missing.',
        {**SYMBOL, **LIMIT},
        ['symbol'],
    ),
    tool(
        'definition',
        'Definition',
        'Show where a Python symbol is defined, with its source. To resolve a name at a '
        'place of use, pass file and line.',
        SYMBOL,
        ['symbol'],
    ),
    tool(
        'diagnostics',
        'Diagnostics',
        'List the errors and warnings of the ty type checker for one Python file, as the file is on disk now.',
        {'file': {'type': 'string', 'description': 'Absolute, or relative to the workspace root.'}},
        ['file'],
    ),
    tool(
        'hover',
        'Type and documentation',
        'Show the type or signature and the docstring of a Python symbol.',
        SYMBOL,
        ['symbol'],
    ),
    tool(
        'references',
        'References',
        'List the places that name a Python symbol, such as imports and calls. Resolved '
        'by type: another symbol with the same name is not listed, and a use through a value without a known type can '
        'be missing. ty looks in one project; a note names the others.',
        {**SYMBOL, **LIMIT},
        ['symbol'],
    ),
]
SCHEMAS = {t['name']: t['inputSchema'] for t in TOOLS}
INSTRUCTIONS = (
    'Python code navigation and type checks with ty. Each call first looks for changes on disk. A change '
    'in an installed package (.venv, site-packages), below a name that starts with a dot, in a folder '
    'that a note calls too large, or through a memory map can stay unseen. Lines and columns start at 1.'
)


def check_arguments(schema: InputSchema, arguments: object) -> str | None:
    """A message about the first argument that does not fit the schema, or None."""
    if not isinstance(arguments, dict):
        return 'arguments must be an object'
    for name in schema['required']:
        if name not in arguments:
            return f'{name} is missing'
    for name, value in arguments.items():
        spec = schema['properties'].get(name)
        if spec is None:
            return f'there is no argument {name}'
        if spec['type'] == 'string' and not isinstance(value, str):
            return f'{name} must be a string'
        if spec['type'] == 'integer' and (type(value) is not int or value < 1):
            return f'{name} must be a whole number from 1'
    return None
