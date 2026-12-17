---
relations:
  works_at: [Person, Organization]
  works_with: [Person, Person]
  lives_in: [Person, Place]
  owns: [Person, Thing]
  married_to: [Person, Person]
  partner_of: [Person, Person]
  knows: [Person, Person]
  uses: [Person, Tool]
  studies: [Person, Subject]
  visits: [Person, Place]
  tests: [Experiment, Model]
  evaluated_on: [Experiment, Dataset]
  belongs_to: [Experiment, Project]
  runs: [Deployment, Model]
  deployed_for: [Deployment, Project]
---
# Memory Schema — Extraction Contract

This file defines the extraction contract that the memory agent uses when
turning a conversation into typed facts and entity relations. It is a
**public, editable schema** — change it here and the LLM extractor picks
up the change on next run, no code edit needed.

> Karpathy LLM-Wiki pattern: the schema is the canonical source. Code
> consumes it; humans edit it.

---

## Output format

The extractor returns a single JSON object:

```json
{
  "facts": [
    {
      "content": "Experiment E17 tested Moonshine.",
      "type": "semantic",
      "confidence": 1.0,
      "category": "tech",
      "keywords": ["...", "..."]
    }
  ],
  "relations": [
    {"fact_index": 0, "source": "E17", "source_type": "Experiment",
     "relation": "tests", "target": "Moonshine", "target_type": "Model"}
  ]
}
```

If nothing is worth extracting, return `{"facts": [], "relations": []}`.

---

## Fact types

Choose one type per fact. Confidence is a number between 0 and 1.

| Type | What it captures | Decay rate |
|------|------------------|------------|
| `semantic` | Enduring truths — name, location, work, skills, identity | Slow |
| `episodic` | Time-bound events — "had a meeting yesterday" | Fast |
| `preference` | Likes / dislikes / settings — "prefers dark theme", "vegetarian" | Medium |
| `procedural` | Behavioral patterns — "checks stock market every morning" | Slow |
| `style` *(Faz 22G)* | Communication style — tone, length, formality, language mix, emoji use | Slowest |

### Style fact extraction (Faz 22G)

Capture **how** the user prefers to communicate, not what they're
saying. Examples:

- "Kullanıcı kısa, doğrudan cevaplar tercih ediyor"
- "Kullanıcı küfür / argo içeren samimi bir dil kullanıyor"
- "Kullanıcı emoji kullanmıyor"
- "Kullanıcı teknik terimleri Türkçe karşılığıyla kullanıyor"
- "Kullanıcı sohbette sen-zamiri yerine siz tercih ediyor"

Extract a `style` fact only when:

- The user explicitly states a preference ("kısa yaz", "Türkçe konuşalım"), **or**
- A pattern is clearly consistent across the conversation (no need to
  count messages — the model judges the strength of the signal).

Use `category: "style"` (added in Faz 22G — see the table below).
Tone facts age very slowly; the decay table reflects that.

---

## Categories (mandatory — pick exactly one per fact)

| Category | Use for |
|----------|---------|
| `location` | Where they live, moves, travel |
| `work` | Job, company, position, industry |
| `tech` | Programming languages, tools, technologies |
| `personal` | Marital status, family, physical traits |
| `preference` | Food, drink, style, theme preferences |
| `interest` | Hobbies, sports, entertainment |
| `habit` | Daily routines, recurring behaviours |
| `finance` | Investments, budget, financial events |
| `health` | Health, diet, nutrition |
| `relationship` | Interpersonal — friends, colleagues, family |
| `style` *(Faz 22G)* | Communication style — tone, length, formality, language mix, emoji use |

> "uncategorized" is **not allowed**. Every fact must commit to a category.
> If no category fits, the fact probably shouldn't be extracted.

---

## Relations vocabulary

Every relation must reference its supporting fact in this response via
a zero-based `fact_index`. Emit the supporting fact even for persistent bonds.

Use only relations declared in the YAML header. The pair is the ordered
source and target type. Include both types in each relation. Preserve observations
without a matching relation as facts. Use the original direction of the claim.

A recorded experiment can have a durable link to a tested model or dataset.
Testing a model is never evidence that a deployment runs it. A constraint for
the current task alone is not a persistent preference. Do not infer a general
procedure from a single successful run.

### When to extract a relation (vs episodic-only)

Relations express **persistent, habitual, or structural** bonds. A
one-off event becomes an episodic fact, not a relation:

| Statement | Episodic fact? | Relation? |
|-----------|----------------|-----------|
| "Ömer HangiKredi'de çalışıyor" | — | `(Ömer, works_at, HangiKredi)` |
| "Zeynep İstanbul'da yaşıyor" | — | `(Zeynep, lives_in, İstanbul)` |
| "Ömer her gün Python yazıyor" | — | `(Ömer, uses, Python)` |
| "Zeynep dün Akasya AVM'ye gitti" | episodic only | NO relation (tek-seferlik) |
| "Murat sabah toplantı yaptı" | episodic only | NO relation (tek-seferlik) |
| "Bugün Ekrem'i aradım" | episodic only | NO relation (tek-seferlik) |

Decision rule: "Will this still be true tomorrow / next week?"
- **Yes** → emit a relation (habit, structural property, role).
- **No** → episodic fact only, skip the relation.

When in doubt, skip the relation. False relations pollute the graph;
missing one-off relations are recoverable from episodic facts.

---

## Confidence

| Score | When to use |
|-------|-------------|
| `1.0` | Explicitly stated by the user |
| `0.7-0.9` | Strongly implied — inference from clear context |
| `0.5-0.7` | Inferred — could plausibly be wrong |
| `< 0.5` | Don't extract; the bar is too low |

Default to `1.0` for direct statements. Use lower scores sparingly and
only when the inference is justifiable.

---

## Keywords

2–5 short search terms per fact. Used for keyword fallback when semantic
search misses. Pick terms a human would naturally search for, not
auto-extracted noun phrases.

---

## Language

Preserve the user's language for proper nouns, preferences, and
quotations. Conjugate fact content in the user's primary conversation
language. (For Turkish users, that's Turkish.)

---

## What NOT to extract

- Greetings, fillers, small talk
- The assistant's own messages or reasoning
- Tool call mechanics ("the agent called search_memory")
- Speculation framed as facts ("maybe Ömer likes coffee")
- Information already known to be invalidated within the same conversation
  (the user said X, then immediately corrected themselves to Y — extract Y only)

---

## AUDN — update decisions

When asked to compare a new fact against existing ones, return:

```json
{"action": "add | update | delete | noop", "target_fact_id": "...", "reason": "..."}
```

| Action | When |
|--------|------|
| `add` | Genuinely new — no overlap with existing |
| `update` | Replaces an existing fact (Istanbul → Ankara, employer change) |
| `delete` | Negation without replacement ("I quit tracking stocks") — invalidate the old, do NOT add a negative fact |
| `noop` | Already known — duplicate or subset |

`target_fact_id` is required for `update` and `delete`, must be `null`
for `add` and `noop`.

---

Edit this file to change the extraction contract. New extraction services
read the current version. Each new fact records its schema fingerprint.
