# BackupGuard

Silent-Corruption Backup Verifier — Gold track, DevOps in Creator Workflows hackathon.
Team: Hustlrs, ABH26-CLD-G14.

This vault is the design knowledge base for BackupGuard. Use the graph view in Obsidian to see how requirements, acceptance criteria, architecture sections, MVP hours, experiments, and faults connect.

## Map of Contents

- [[00_Map of Contents]] — central hub for every note in this vault
- [[PRD]] — product goals, scope, success metrics
- [[SRS]] — requirements (FR-01 to FR-18), acceptance criteria (AC-01 to AC-25), traceability, Gold gate
- [[MVP]] — 24-hour build plan, user workflow, tech stack
- [[ARCHITECTURE]] — design (store layout, manifest format, scheduler, IAM policy, stress cases)
- [[actual_Problem_Statement]] — the official problem statement (overrides all other docs)

## Requirement notes

- [[FR-01]] — Register a dataset
- [[FR-05]] — L1 completeness check
- [[FR-12]] — Fault injection

## Acceptance criteria notes

- [[AC-01]] — Signed manifest and backup files
- [[AC-05]] — L3 detects silent bit flips
- [[AC-09]] — Reproducible benchmark

## Status notes

- [[Statuses]] — full status model from SRS section 2.6

## Experiment notes

- [[Experiments]] — E1 to E7, ablation, density, stress

## Tags used in this vault

#requirement #acceptance #experiment #fault #status #architecture #gold

## Current state

Specs only. No implementation code yet. Build starts at [[MVP]] hour 2 (storage interface).
