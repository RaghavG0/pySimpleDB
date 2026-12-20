### pySimpleDB: Query Optimization and Indexing

This repository is a fork of [CWSwastik/pySimpleDB](https://github.com/CWSwastik/pySimpleDB), a Python implementation of [SimpleDB](https://cs.bc.edu/~sciore/simpledb/) originally authored by [Edward Sciore](https://www.bc.edu/bc-web/schools/morrissey/departments/computer-science/people/faculty-directory/edward-sciore.html) [1, 2].

The team behind this fork did **not** build the database engine. The storage layer, buffer pool, transactions, logging and recovery, metadata manager, SQL parser, basic planner and benchmark harness all come from the upstream project. The team's contribution is limited to the **query optimizer and indexing layer**, which lives entirely in [`solution.py`](solution.py). No other engine file was modified, so `solution.py` can be dropped into the stock harness on its own.

### Authors

Group 52: Tanvi Seth, Sonakshi Bhaumik, Vidith Bothra, Shahil Singh, Raghav Gulati and Prateek Bagri.

### What the team implemented

All of the following is in `solution.py`.

- **`BetterQueryPlanner`** (selection pushdown and join reordering)
  - Classifies each `WHERE` term by the tables it references: single-table terms, join terms between two tables, and anything left over.
  - Pushes single-table predicates down so they filter each base table before any join.
  - Estimates the cardinality of each filtered base table from the catalog's record counts and distinct-value statistics.
  - Builds a greedy left-deep join tree: it starts from the smallest estimated relation, then repeatedly attaches the cheapest table that is join-connected to the current result, so it avoids unnecessary cartesian products. Each join predicate is applied as soon as both of its sides are available.
- **`BTreeIndex`**: an exact-match B-tree with `insert` and `search`. Leaves store lists of `RecordID`s, so duplicate keys are handled naturally.
- **`CompositeIndex`**: a B-tree over tuple keys for multi-column equality lookups, such as `(sec_semester, sec_year)`.
- **`IndexSelectPlan` / `IndexScan`**: turn a `field = constant` predicate into direct `RecordID` probes instead of a full table scan. When several indexes apply, the planner picks the most selective one.
- **`IndexJoinPlan` / `IndexJoinScan`**: an index nested-loop join. The outer relation is streamed normally, and the inner relation is probed through an index on its join attribute instead of being rescanned.
- **`IndexQueryPlanner`**: uses indexes for selections and joins. On its own it keeps the original join order (`index` mode). When given a `BetterQueryPlanner`, it also reorders joins and favours tables whose join attribute is indexed (`full` mode).
- **`create_indexes`**: builds every requested single-column and composite index in one pass over each indexed table.

#### Design choices

- **General, not benchmark-specific.** The planner reasons over the parsed predicate structure and the schemas exposed by `MetadataMgr`. It does not reference table names such as `Student` or `Section`, and it does not branch on the query name.
- **Reuses the engine's abstractions.** Plans and scans are built on the existing `TablePlan`, `SelectPlan`, `ProductPlan`, `ProjectPlan`, `TableScan` and `RecordID` classes.
- **In-memory indexes.** The B-tree indexes are kept in memory and rebuilt by `create_indexes` on each run. They are not persisted to disk.

### Benchmark

The harness (`benchmark.py`, provided by the upstream repository) creates five tables (Student 100 rows, Instructor 50, Course 20, Section 300, Enrollment 500) and runs three queries in four modes:

| Mode | Planner |
|---|---|
| `baseline` | Stock `BasicQueryPlanner`: no optimization, no indexes |
| `opt` | `BetterQueryPlanner`: pushdown and join reordering, no indexes |
| `index` | `IndexQueryPlanner`: indexes, original join order |
| `full` | `IndexQueryPlanner` wrapping `BetterQueryPlanner`: both |

Queries:

- **Q1**: `Student ⋈ Enrollment ⋈ Section ⋈ Course` where `c_department = 'CS'`
- **Q2**: `Student ⋈ Enrollment` where `e_grade = 'NC'`
- **Q3**: `Instructor ⋈ Section` where `sec_semester = 'Fall' and sec_year = 2024`

#### Results

Numbers from the team's final report. Times depend on the machine, but row counts and block accesses are deterministic: a fresh re-run of every non-timeout cell reproduced the same rows and block accesses.

| Query | Mode | Rows | Time (s) | Block accesses |
|---|---|---:|---:|---:|
| Q1 | baseline | n/a | timed out (>300 s) | n/a |
| Q1 | opt | 103 | 0.1647 | 369 |
| Q1 | index | 103 | 0.0145 | 361 |
| Q1 | full | 103 | **0.0112** | **128** |
| Q2 | baseline | 86 | 0.1853 | 1011 |
| Q2 | opt | 86 | 0.0539 | 191 |
| Q2 | index | 86 | 0.0063 | 178 |
| Q2 | full | 86 | **0.0054** | **50** |
| Q3 | baseline | 25 | 0.0660 | 310 |
| Q3 | opt | 25 | 0.0091 | 43 |
| Q3 | index | 25 | 0.0081 | 105 |
| Q3 | full | 25 | **0.0073** | **34** |

#### Observations

- **Full mode wins on every query.** It cuts block accesses on Q2 from 1011 to 50 (about 20x) and on Q3 from 310 to 34 (about 9x).
- **Q1 baseline is infeasible.** The stock planner builds the full four-way cartesian product before filtering and did not finish within 300 s. The `full` plan answers the same query in about 11 ms.
- **Pushdown alone helps a lot.** On Q3, `opt` mode drops from 310 to 43 block accesses with no indexes, because the selective `Section` predicates run before the join grows.
- **Indexes alone also help.** On Q1, `index` mode keeps the original join order and still finishes in about 15 ms with 361 block accesses.
- **Composite indexes pay off when several equalities hit one table**, as with `(sec_semester, sec_year)` on Q3.

### How to run

Requires Python 3 and no third-party packages.

```bash
python main.py --query Q1 --mode baseline   # Q1 baseline takes several minutes
python main.py --query Q1 --mode opt
python main.py --query Q1 --mode index
python main.py --query Q1 --mode full

python main.py --query Q2 --mode full
python main.py --query Q3 --mode full

python main.py --mode full                  # all queries in one mode
python main.py --help
```

Each run deletes and rebuilds the `benchmarkdb/` directory in the current folder.

### Repository layout

| File | Origin |
|---|---|
| `solution.py` | **Written by the team**: optimizer, indexes and index-backed plans |
| `solution.example.py` | Upstream: the stub that `solution.py` replaces |
| `main.py`, `benchmark.py` | Upstream: benchmark harness |
| `FileSystem.py`, `BufferPool.py`, `Transaction.py`, `Record.py`, `Metadata.py`, `Parser.py`, `Planner.py`, `RelationalOp.py` | Upstream: pySimpleDB engine |
| `bundled_tests.py` | Upstream: tests |

Every file except `solution.py` and this README is byte-for-byte identical to upstream.

### Underlying engine (upstream, not modified)

For reference, the upstream pySimpleDB engine provides:

- **ACID transactions**: logging and recovery for atomicity and durability, and two-phase locking for serializable isolation.
- **Storage and buffer pool**: block-based file access with a fixed-size buffer pool and FIFO replacement.
- **Concurrency**: shared and exclusive block-level locks with time-limit deadlock detection.
- **Recovery**: undo-only write-ahead logging with quiescent checkpoints.
- **SQL subset**: integers and fixed-length strings, `SELECT` with equality predicates, and simplified `CREATE`, `UPDATE` and `DELETE`.

### References

- [1] Book: [Database Design and Implementation by Edward Sciore](https://link.springer.com/book/10.1007/978-3-030-33836-7)
- [2] Article: [SimpleDB: a simple java-based multiuser system for teaching database internals](https://dl.acm.org/doi/abs/10.1145/1227504.1227498)
