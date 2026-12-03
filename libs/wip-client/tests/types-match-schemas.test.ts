import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'
import { CLIENT_ONLY, MAPPED, SERVICES, type Mapping } from './types-schema-map'

// @wip/client's types are written by hand. Nothing compared them with the
// specs the services serve (schemas/*.json, which the services' own tests keep
// equal to the code), so a request model could gain fields an app had no way
// to send: BackupRequest fell six fields behind.
//
// This compares field NAMES, both ways, for every exported object type: each
// one is compared with the schema component (or an operation's query
// parameters) it describes, and a field one side has and the other does not
// fails, unless the map gives the reason it differs. A type the map does not
// mention is compared with the component of the same name when exactly one
// service has one; otherwise it must be mapped or listed as client-only, so a
// new type cannot slip past. A name listed as client-only expires when a
// component of that name appears; a type with no properties is still compared
// with a same-named component, and then lacks every field that component has,
// while one no component shares its name needs no map entry. Field types
// and optionality are not compared: the hand-written types keep their narrowed
// unions and their docs.

const here = dirname(fileURLToPath(import.meta.url))
const libDir = resolve(here, '..')
const schemaDir = resolve(libDir, '../../schemas')

type Spec = {
  components?: { schemas?: Record<string, SchemaObject> }
  paths: Record<string, Record<string, { parameters?: { in: string; name: string }[] }>>
}
type SchemaObject = { properties?: Record<string, unknown>; allOf?: { $ref?: string }[] }

const specs: Record<string, Spec> = Object.fromEntries(
  SERVICES.map((s) => [s, JSON.parse(readFileSync(resolve(schemaDir, `${s}.json`), 'utf-8')) as Spec]),
)

function componentKeys(service: string, name: string): string[] | undefined {
  const schemas = specs[service]?.components?.schemas ?? {}
  const seen = new Set<string>()
  const walk = (n: string): string[] | undefined => {
    const c = schemas[n]
    if (!c || seen.has(n)) return c ? [] : undefined
    seen.add(n)
    const own = Object.keys(c.properties ?? {})
    const inherited = (c.allOf ?? []).flatMap((part) => (part.$ref ? (walk(part.$ref.split('/').pop()!) ?? []) : []))
    return [...own, ...inherited]
  }
  return walk(name)
}

function queryKeys(service: string, method: string, path: string): string[] | undefined {
  const op = specs[service]?.paths[path]?.[method.toLowerCase()]
  return op ? (op.parameters ?? []).filter((p) => p.in === 'query').map((p) => p.name) : undefined
}

// "registry#NamespaceResponse" names a schema component; "registry GET /api/registry/entries"
// names an operation, whose query parameters are the keys.
function targetKeys(target: string): string[] | undefined {
  const component = /^([\w-]+)#(.+)$/.exec(target)
  if (component) return componentKeys(component[1], component[2])
  const operation = /^([\w-]+) (GET|POST|PUT|PATCH|DELETE) (\S+)$/.exec(target)
  if (operation) return queryKeys(operation[1], operation[2], operation[3])
  return undefined
}

function sameNamed(name: string): string[] {
  return SERVICES.filter((s) => specs[s].components?.schemas?.[name]).map((s) => `${s}#${name}`)
}

// The client's exported object types and their property names, as the
// compiler sees them (inherited members included).
function clientTypes(): Map<string, string[]> {
  const parsed = ts.getParsedCommandLineOfConfigFile(resolve(libDir, 'tsconfig.json'), {}, {
    ...ts.sys,
    onUnRecoverableConfigFileDiagnostic: (d) => {
      throw new Error(ts.flattenDiagnosticMessageText(d.messageText, '\n'))
    },
  })
  const entry = resolve(libDir, 'src/types/index.ts')
  const program = ts.createProgram([entry], parsed!.options)
  const checker = program.getTypeChecker()
  const moduleSymbol = checker.getSymbolAtLocation(program.getSourceFile(entry)!)!
  const out = new Map<string, string[]>()
  for (const exported of checker.getExportsOfModule(moduleSymbol)) {
    const symbol = exported.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(exported) : exported
    if (!(symbol.flags & (ts.SymbolFlags.Interface | ts.SymbolFlags.TypeAlias))) continue
    const type = checker.getDeclaredTypeOfSymbol(symbol)
    if (!(type.flags & (ts.TypeFlags.Object | ts.TypeFlags.Intersection))) continue
    const props = checker.getPropertiesOfType(type).map((p) => p.name)
    // An empty list is kept: dropping it here would take the type out of the
    // comparison without a word, which is the drift this test exists to catch.
    out.set(exported.name, props)
  }
  return out
}

function problemsFor(name: string, keys: string[], mapping: Mapping): string[] {
  const schemaKeys = targetKeys(mapping.target)
  if (!schemaKeys) return [`${name}: ${mapping.target} names no component or operation in schemas/`]
  const problems: string[] = []
  const have = new Set(keys)
  const want = new Set(schemaKeys)
  const omitted = mapping.omit ?? {}
  const extra = mapping.extra ?? {}
  const missing = schemaKeys.filter((k) => !have.has(k) && !(k in omitted))
  const unknown = keys.filter((k) => !want.has(k) && !(k in extra))
  if (missing.length) problems.push(`${name} lacks ${missing.join(', ')}, which ${mapping.target} has`)
  if (unknown.length) problems.push(`${name} has ${unknown.join(', ')}, which ${mapping.target} does not`)
  // An exception that no longer applies is removed, or it hides the next drift.
  for (const k of Object.keys(omitted)) {
    if (have.has(k) || !want.has(k)) problems.push(`${name}: omit.${k} is stale (the client has it, or the schema does not)`)
  }
  for (const k of Object.keys(extra)) {
    if (!have.has(k) || want.has(k)) problems.push(`${name}: extra.${k} is stale (the client lacks it, or the schema has it)`)
  }
  return problems
}

describe("@wip/client's types match the served specs", () => {
  const types = clientTypes()

  it('every exported object type is compared, or says why it cannot be', () => {
    const problems: string[] = []
    for (const [name, keys] of types) {
      if (name in MAPPED) continue
      const hits = sameNamed(name)
      if (name in CLIENT_ONLY) {
        // Listing a name as client-only says the schemas have nothing of it;
        // the day they do, the type describes a component and maps to it.
        if (hits.length) problems.push(`${name} is listed as client-only, but the schemas now have a component of that name (${hits.join(', ')}); map it`)
        continue
      }
      // A type with no properties has no fields to compare: a free-form shape
      // with nothing of that name in the schemas needs no map entry.
      if (!keys.length && !hits.length) continue
      if (hits.length === 0) problems.push(`${name}: no schema component of that name; map it in tests/types-schema-map.ts or list it as client-only`)
      if (hits.length > 1) problems.push(`${name}: ${hits.join(' and ')} share the name; map it to one`)
    }
    for (const name of [...Object.keys(MAPPED), ...Object.keys(CLIENT_ONLY)]) {
      if (!types.has(name)) problems.push(`${name} is in tests/types-schema-map.ts but no longer an exported object type`)
      if (name in MAPPED && name in CLIENT_ONLY) problems.push(`${name} is both mapped and client-only`)
    }
    expect(problems).toEqual([])
  })

  it('every compared type has exactly the fields its schema has', () => {
    const problems: string[] = []
    for (const [name, keys] of types) {
      if (name in CLIENT_ONLY) continue
      const mapping = MAPPED[name] ?? (sameNamed(name).length === 1 ? { target: sameNamed(name)[0] } : undefined)
      if (mapping) problems.push(...problemsFor(name, keys, mapping))
    }
    expect(problems).toEqual([])
  })
})
