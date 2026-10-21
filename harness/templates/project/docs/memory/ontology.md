# Tag ontology

Every tag of a memory note or a task is `namespace/value` (lowercase, kebab-case, nested values
allowed: `area/ui/controls`). Only the namespaces listed here are accepted by `harness mem lint`;
adding one is a small decision of its own (write why below). Values are free, but lint warns when
two values look alike (`area/render` and `area/rendering`): keep one.

<!-- harness:managed begin namespaces -->
- `area/` — part of the product or codebase the note is about (`area/ui`, `area/data`).
- `module/` — a code module or package, for pitfalls that bite one place (`module/sorting`).
- `topic/` — cross-cutting subject (`topic/performance`, `topic/reproducibility`, `topic/licensing`).
- `tool/` — an external tool, library or service (`tool/pytorch`, `tool/vite`).
- `risk/` — what goes wrong if the note is ignored (`risk/data-loss`, `risk/flaky-test`).
- `agents/` — how the agents work on this project (`agents/review`, `agents/context-cost`).
<!-- harness:managed end namespaces -->

## Project namespaces

(none yet)
