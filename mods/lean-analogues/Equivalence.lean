import Lean

/- Run explicitly against a trusted compiled module. No theorem is inferred
   from a graph edge, a label, or the equality of two proof terms. -/
open Lean

namespace AtlasLean

/-- Load the exact constant and inspect the transitive assumptions of its proof. -/
def checked (env : Environment) (name : Name) : IO ConstantInfo := do
  let some info := env.find? name | throw <| IO.userError s!"unknown constant {name}"
  let ctx : Core.Context := { fileName := "<atlas>", fileMap := default }
  let (axioms, _) ← (collectAxioms name : CoreM _).toIO ctx { env }
  for ax in axioms do
    unless #[`propext, `Quot.sound, `Classical.choice].contains ax do
      throw <| IO.userError s!"{name} depends on unsupported axiom {ax}"
  return info

/-- Compare theorem statements or named propositions. Keep universe parameters general. -/
def statement (info : ConstantInfo) (levels : List Level) : IO Expr := do
  unless info.levelParams.length == levels.length do
    throw <| IO.userError "different universe parameter counts"
  if info.isTheorem then return info.instantiateTypeLevelParams levels
  if info.isDefinition && info.type == mkSort .zero then
    return mkConst info.name levels
  throw <| IO.userError s!"{info.name} must be a theorem or a definition of type Prop"

/-- Compare closed propositions in the kernel. A kernel error must never count as a match. -/
def same (env : Environment) (a b : Expr) : IO Bool := do
  match Kernel.isDefEq env {} a b with
  | .ok result => return result
  | .error _ => throw <| IO.userError "kernel comparison failed"

/-- Split a pointwise equivalence and restore the complete binder telescope on each side. -/
partial def sides (type : Expr) : Option (Expr × Expr) := do
  if type.isAppOfArity ``Iff 2 then
    return (type.appFn!.appArg!, type.appArg!)
  let .forallE n domain body bi := type | none
  let (a, b) ← sides body
  return (.forallE n domain a bi, .forallE n domain b bi)

/-- A witness must prove the requested pair, in either orientation. -/
def witnessMatches (env : Environment) (name : Name) (levels : List Level)
    (a b : Expr) : IO Bool := do
  let info ← checked env name
  unless info.isTheorem do throw <| IO.userError "expected an equivalence theorem"
  let some (p, q) := sides (← statement info levels)
    | throw <| IO.userError "expected an Iff conclusion"
  if (← same env a p) && (← same env b q) then return true
  return (← same env a q) && (← same env b p)

/-- Produce evidence for the named pair only. A failed comparison is inconclusive. -/
def comparePair (mod lhs rhs : Name) (witness : Option Name) : IO UInt32 := do
  if lhs == rhs then throw <| IO.userError "choose two distinct declarations"
  let env ← importModules #[{module := mod}] {}
  let first ← checked env lhs
  let levels := first.levelParams.map mkLevelParam
  let a ← statement first levels
  let b ← statement (← checked env rhs) levels
  let mut status := "unknown"
  if let some name := witness then
    if ← witnessMatches env name levels a b then
      status := "proved-iff"
  else if ← same env a b then
    status := "definitionally-equal"
  IO.println (Json.mkObj [
    ("module", toJson mod), ("left", toJson lhs), ("right", toJson rhs),
    ("witness", toJson witness), ("status", toJson status),
    ("lean", toJson Lean.versionString)]).compress
  return if status == "unknown" then 2 else 0

/-- Search declarations owned by one compiled module. Imports can supply the search
    key, but do not enlarge the candidate set. Surface all exclusions and caps. -/
def findMatches (mod target : Name) : IO UInt32 := do
  let env ← importModules #[{module := mod}] {}
  let some idx := env.getModuleIdx? mod | throw <| IO.userError "module not found"
  let names := env.header.moduleData[idx]!.constNames
  let first ← checked env target
  let levels := first.levelParams.map mkLevelParam
  let a ← statement first levels
  let mut matchesFound : Array Name := #[]
  let mut visited := 0
  let mut rejected := 0
  for name in names do
    if visited == 4096 || matchesFound.size == 64 then break
    visited := visited + 1
    if name == target then continue
    let some info := env.find? name | continue
    if info.levelParams.length != levels.length then continue
    unless info.isTheorem || (info.isDefinition && info.type == mkSort .zero) do continue
    if ← same env a (← statement info levels) then
      try
        discard <| checked env name
        matchesFound := matchesFound.push name
      catch _ =>
        rejected := rejected + 1
  IO.println (Json.mkObj [
    ("module", toJson mod), ("target", toJson target), ("lean", toJson Lean.versionString),
    ("definitionallyEqual", toJson matchesFound), ("rejected", toJson rejected),
    ("visited", toJson visited), ("truncated", toJson (decide (visited < names.size)))]).compress
  return 0

end AtlasLean

/-- Read names as data. The verifier never constructs source code from CLI arguments. -/
def main (args : List String) : IO UInt32 := do
  match args with
  | [m, a] => AtlasLean.findMatches m.toName a.toName
  | [m, a, b] => AtlasLean.comparePair m.toName a.toName b.toName none
  | [m, a, b, proof] => AtlasLean.comparePair m.toName a.toName b.toName (some proof.toName)
  | _ => throw <| IO.userError "expected MODULE LEFT [RIGHT [IFF_THEOREM]]"
