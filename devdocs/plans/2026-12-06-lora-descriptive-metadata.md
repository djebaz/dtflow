# Centralized LoRA descriptive metadata (#668)

## Contract and sequence

Implement within one PR: additive SQLite records/associations, transactional legacy migration, bounded source extraction, existing-response Civitai retention, and shared local lookup consumed by existing desktop metadata readers. No tests or renders are created, modified or executed by the development agent. No provider requests, conversion/inference or uploads are authorized for validation.

Records distinguish embedded declarations keyed by original source content, legacy output-associated observations and provider/version/file observations. Output associations use recorded content identities, never names. User-editable trigger words remain in the existing content record. Legacy index values cannot identify their original source reliably and must not be assigned to a guessed source.

Migration copies allowlisted legacy metadata in a SQLite transaction. Committed immutable legacy rows are its idempotence receipts. JSON remains an untouched historical recovery copy, never a descriptive-write target. Failed migration does not retire legacy data or report completion. A verified source selected again enriches its own source record without replacing legacy observations or user edits.

## Evidence

Implementation in progress. Source/static checks, GitHub CI and owner Windows acceptance are separate. No runtime, migration-fault, source-deletion or provider acceptance is claimed.
