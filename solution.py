from bisect import bisect_left
from Planner import TablePlan, SelectPlan, ProjectPlan, ProductPlan
from RelationalOp import Predicate, Term, Expression, Constant
from Record import TableScan, RecordID, Schema


# ---------------------------------------------------------------------------
# Small utility helpers
# ---------------------------------------------------------------------------

def _make_predicate(terms):
    pred = Predicate()
    pred.terms = list(terms)
    return pred


def _term_fields(term):
    fields = []
    for expr in (term.lhs, term.rhs):
        if not isinstance(expr.exp_value, Constant):
            fields.append(expr.exp_value)
    return tuple(fields)



def _field_and_constant(term):
    lhs = term.lhs.exp_value
    rhs = term.rhs.exp_value
    if isinstance(lhs, Constant) and not isinstance(rhs, Constant):
        return rhs, lhs.const_value
    if not isinstance(lhs, Constant) and isinstance(rhs, Constant):
        return lhs, rhs.const_value
    return None



def _field_pair(term):
    lhs = term.lhs.exp_value
    rhs = term.rhs.exp_value
    if isinstance(lhs, Constant) or isinstance(rhs, Constant):
        return None
    return lhs, rhs



def _estimate_after_terms(base_rows, distinct_fn, terms):
    est = max(1, int(base_rows))
    for term in terms:
        fc = _field_and_constant(term)
        if fc is not None:
            field_name, _ = fc
            try:
                distinct = distinct_fn(field_name)
            except Exception:
                distinct = max(2, int(base_rows) // 3)
            distinct = max(2, int(distinct))
            est = max(1, est // distinct)
    return est


# ---------------------------------------------------------------------------
# Better query planner
# ---------------------------------------------------------------------------

class BetterQueryPlanner:
    """Greedy left-deep optimizer with selection pushdown and join reordering."""

    def __init__(self, mm):
        self.mm = mm

    def createPlan(self, tx, query_data):
        helper = _PlanBuilder(self.mm, None, reorder=True, use_indexes=False)
        return helper.build(tx, query_data)


# ---------------------------------------------------------------------------
# In-memory B-tree implementation
# ---------------------------------------------------------------------------

class _BTreeNode:
    def __init__(self, leaf=True):
        self.leaf = leaf
        self.keys = []
        self.values = []       # only used for leaves: list[list[RecordID]]
        self.children = []


class BTreeIndex:
    """Exact-match B-tree index over a single key.

    The implementation is fully in-memory, which keeps integration simple while
    still exposing the expected insert/search interface.
    """

    def __init__(self, tx, index_name, key_type, key_length, min_degree=8):
        self.tx = tx
        self.index_name = index_name
        self.key_type = key_type
        self.key_length = key_length
        self.t = max(2, int(min_degree))
        self.root = _BTreeNode(leaf=True)

    def _search_node(self, node, key):
        i = bisect_left(node.keys, key)
        if node.leaf:
            if i < len(node.keys) and node.keys[i] == key:
                return node.values[i]
            return []
        if i < len(node.keys) and node.keys[i] == key:
            i += 1
        return self._search_node(node.children[i], key)

    def search(self, key_value):
        return list(self._search_node(self.root, key_value))

    def _split_child(self, parent, child_idx):
        t = self.t
        child = parent.children[child_idx]
        new_child = _BTreeNode(leaf=child.leaf)

        if child.leaf:
            new_child.keys = child.keys[t - 1:]
            new_child.values = child.values[t - 1:]
            child.keys = child.keys[:t - 1]
            child.values = child.values[:t - 1]
            split_key = new_child.keys[0]
        else:
            split_key = child.keys[t - 1]
            new_child.keys = child.keys[t:]
            new_child.children = child.children[t:]
            child.keys = child.keys[:t - 1]
            child.children = child.children[:t]

        parent.keys.insert(child_idx, split_key)
        parent.children.insert(child_idx + 1, new_child)

    def _insert_nonfull(self, node, key, record_id):
        if node.leaf:
            i = bisect_left(node.keys, key)
            if i < len(node.keys) and node.keys[i] == key:
                node.values[i].append(record_id)
            else:
                node.keys.insert(i, key)
                node.values.insert(i, [record_id])
            return

        i = bisect_left(node.keys, key)
        if i < len(node.keys) and node.keys[i] == key:
            i += 1
        if len(node.children[i].keys) == (2 * self.t) - 1:
            self._split_child(node, i)
            if key >= node.keys[i]:
                i += 1
        self._insert_nonfull(node.children[i], key, record_id)

    def insert(self, key_value, record_id):
        root = self.root
        if len(root.keys) == (2 * self.t) - 1:
            new_root = _BTreeNode(leaf=False)
            new_root.children.append(root)
            self._split_child(new_root, 0)
            self.root = new_root
            self._insert_nonfull(new_root, key_value, record_id)
        else:
            self._insert_nonfull(root, key_value, record_id)

    def close(self):
        return None


class CompositeIndex:
    """Composite exact-match index implemented as a B-tree over tuple keys."""

    def __init__(self, tx, index_name, field_names, field_types, field_lengths):
        self.tx = tx
        self.index_name = index_name
        self.field_names = tuple(field_names)
        self.field_types = tuple(field_types)
        self.field_lengths = tuple(field_lengths)
        self.bt = BTreeIndex(tx, index_name, 'tuple', sum(field_lengths))

    def insert(self, field_values, record_id):
        self.bt.insert(tuple(field_values), record_id)

    def search(self, field_values):
        return self.bt.search(tuple(field_values))

    def close(self):
        self.bt.close()


# ---------------------------------------------------------------------------
# Index-backed scans/plans
# ---------------------------------------------------------------------------

class IndexScan:
    """Scan over a table using a pre-built index and exact-match key lookup."""

    def __init__(self, table_scan, index, search_key):
        self.table_scan = table_scan
        self.index = index
        self.search_key = search_key
        self.rids = list(index.search(search_key))
        self.pos = -1

    def beforeFirst(self):
        self.pos = -1

    def nextRecord(self):
        self.pos += 1
        if self.pos >= len(self.rids):
            return False
        self.table_scan.moveToRecordID(self.rids[self.pos])
        return True

    def getInt(self, field_name):
        return self.table_scan.getInt(field_name)

    def getString(self, field_name):
        return self.table_scan.getString(field_name)

    def getVal(self, field_name):
        return self.table_scan.getVal(field_name)

    def hasField(self, field_name):
        return self.table_scan.hasField(field_name)

    def closeRecordPage(self):
        self.table_scan.closeRecordPage()


class IndexSelectPlan:
    def __init__(self, tx, table_name, mm, index, search_key):
        self.tx = tx
        self.table_name = table_name
        self.mm = mm
        self.layout = mm.getLayout(tx, table_name)
        self.table_plan = TablePlan(tx, table_name, mm)
        self.index = index
        self.search_key = search_key

    def open(self):
        return IndexScan(TableScan(self.tx, self.table_name, self.layout), self.index, self.search_key)

    def blocksAccessed(self):
        return max(1, len(self.index.search(self.search_key)))

    def recordsOutput(self):
        return len(self.index.search(self.search_key))

    def distinctValues(self, field_name):
        return self.table_plan.distinctValues(field_name)

    def plan_schema(self):
        return self.layout.schema


class IndexJoinScan:
    """Index nested-loop join where the inner relation is probed via an index."""

    def __init__(self, outer_scan, tx, table_name, layout, index, outer_field, inner_pred=None):
        self.outer_scan = outer_scan
        self.tx = tx
        self.table_name = table_name
        self.layout = layout
        self.index = index
        self.outer_field = outer_field
        self.inner_pred = inner_pred if inner_pred is not None else _make_predicate([])
        self.inner_scan = TableScan(tx, table_name, layout)
        self.current_rids = []
        self.current_pos = 0

    def beforeFirst(self):
        if hasattr(self.outer_scan, 'beforeFirst'):
            self.outer_scan.beforeFirst()
        self.current_rids = []
        self.current_pos = 0

    def nextRecord(self):
        while True:
            while self.current_pos < len(self.current_rids):
                rid = self.current_rids[self.current_pos]
                self.current_pos += 1
                self.inner_scan.moveToRecordID(rid)
                if self.inner_pred.isSatisfied(self.inner_scan):
                    return True

            if not self.outer_scan.nextRecord():
                return False

            search_key = self.outer_scan.getVal(self.outer_field)
            self.current_rids = list(self.index.search(search_key))
            self.current_pos = 0

    def getInt(self, field_name):
        if self.outer_scan.hasField(field_name):
            return self.outer_scan.getInt(field_name)
        return self.inner_scan.getInt(field_name)

    def getString(self, field_name):
        if self.outer_scan.hasField(field_name):
            return self.outer_scan.getString(field_name)
        return self.inner_scan.getString(field_name)

    def getVal(self, field_name):
        if self.outer_scan.hasField(field_name):
            return self.outer_scan.getVal(field_name)
        return self.inner_scan.getVal(field_name)

    def hasField(self, field_name):
        return self.outer_scan.hasField(field_name) or self.inner_scan.hasField(field_name)

    def closeRecordPage(self):
        self.outer_scan.closeRecordPage()
        self.inner_scan.closeRecordPage()


class IndexJoinPlan:
    def __init__(self, tx, outer_plan, table_name, mm, index, outer_field, inner_pred=None):
        self.tx = tx
        self.outer_plan = outer_plan
        self.table_name = table_name
        self.mm = mm
        self.layout = mm.getLayout(tx, table_name)
        self.index = index
        self.outer_field = outer_field
        self.inner_pred = inner_pred if inner_pred is not None else _make_predicate([])
        self.table_plan = TablePlan(tx, table_name, mm)

        self.schema = Schema()
        self.schema.field_info = {
            **self.outer_plan.plan_schema().field_info.copy(),
            **self.layout.schema.field_info.copy(),
        }

    def open(self):
        return IndexJoinScan(
            self.outer_plan.open(),
            self.tx,
            self.table_name,
            self.layout,
            self.index,
            self.outer_field,
            self.inner_pred,
        )

    def blocksAccessed(self):
        return self.outer_plan.blocksAccessed() + self.table_plan.blocksAccessed()

    def recordsOutput(self):
        return max(1, self.outer_plan.recordsOutput())

    def distinctValues(self, field_name):
        if field_name in self.outer_plan.plan_schema().field_info:
            return self.outer_plan.distinctValues(field_name)
        return self.table_plan.distinctValues(field_name)

    def plan_schema(self):
        return self.schema


# ---------------------------------------------------------------------------
# Index-aware planner
# ---------------------------------------------------------------------------

class IndexQueryPlanner:
    """Uses exact-match indexes for selections and join probes when available."""

    def __init__(self, mm, indexes, better_planner=None):
        self.mm = mm
        self.indexes = indexes or {}
        self.reorder = better_planner is not None

    def createPlan(self, tx, query_data):
        helper = _PlanBuilder(self.mm, self.indexes, reorder=self.reorder, use_indexes=True)
        return helper.build(tx, query_data)


# ---------------------------------------------------------------------------
# Shared planner construction logic
# ---------------------------------------------------------------------------

class _PlanBuilder:
    def __init__(self, mm, indexes, reorder, use_indexes):
        self.mm = mm
        self.indexes = indexes or {}
        self.reorder = reorder
        self.use_indexes = use_indexes

    def build(self, tx, query_data):
        all_terms = list(query_data['predicate'].terms)

        table_layouts = {t: self.mm.getLayout(tx, t) for t in query_data['tables']}
        table_fields = {t: set(layout.schema.getFields()) for t, layout in table_layouts.items()}
        field_owner = {}
        for t, fields in table_fields.items():
            for f in fields:
                field_owner.setdefault(f, t)

        local_terms = {t: [] for t in query_data['tables']}
        join_terms = []
        deferred_terms = []
        for term in all_terms:
            fields = _term_fields(term)
            owners = {field_owner.get(f) for f in fields if field_owner.get(f) is not None}
            if len(owners) == 1:
                local_terms[next(iter(owners))].append(term)
            elif len(owners) >= 2:
                join_terms.append(term)
            else:
                deferred_terms.append(term)

        base_info = {}
        for table_name in query_data['tables']:
            info = self._build_base_plan(tx, table_name, local_terms[table_name])
            info['table_name'] = table_name
            info['fields'] = set(info['plan'].plan_schema().getFields())
            base_info[table_name] = info

        applied = set(id(t) for t in deferred_terms)
        current = None
        current_fields = set()
        current_est = None
        remaining = list(query_data['tables'])

        if self.reorder:
            start_table = min(remaining, key=lambda t: base_info[t]['est_rows'])
            remaining.remove(start_table)
            start = base_info[start_table]
            current = start['plan']
            current_fields = set(start['fields'])
            current_est = start['est_rows']
            applied.update(id(t) for t in start['applied_terms'])
        else:
            start_table = remaining.pop(0)
            start = base_info[start_table]
            current = start['plan']
            current_fields = set(start['fields'])
            current_est = start['est_rows']
            applied.update(id(t) for t in start['applied_terms'])

        while remaining:
            if self.reorder:
                next_table = self._choose_next_table(remaining, current_fields, base_info, join_terms, table_fields)
                remaining.remove(next_table)
            else:
                next_table = remaining.pop(0)

            current, current_fields, current_est, newly_applied = self._attach_table(
                tx,
                current,
                current_fields,
                current_est,
                next_table,
                base_info[next_table],
                join_terms,
                table_fields,
                applied,
            )
            applied.update(id(t) for t in newly_applied)

        final_terms = [t for t in all_terms if id(t) not in applied]
        if final_terms:
            current = SelectPlan(current, _make_predicate(final_terms))

        return ProjectPlan(current, *query_data['fields'])

    def _build_base_plan(self, tx, table_name, terms):
        table_plan = TablePlan(tx, table_name, self.mm)
        applied_terms = []
        est_rows = table_plan.recordsOutput()
        indexes_for_table = self.indexes.get(table_name, {})

        field_constants = {}
        for term in terms:
            fc = _field_and_constant(term)
            if fc is not None:
                field_constants[fc[0]] = fc[1]

        plan = table_plan

        if self.use_indexes and indexes_for_table:
            best_plan = None
            best_est = est_rows
            best_terms = []

            for key, index_obj in indexes_for_table.items():
                if isinstance(key, tuple):
                    if all(field in field_constants for field in key):
                        search_key = tuple(field_constants[field] for field in key)
                        rids = index_obj.search(search_key)
                        est = max(1, len(rids)) if rids else 1
                        if est < best_est:
                            best_plan = IndexSelectPlan(tx, table_name, self.mm, index_obj, search_key)
                            best_est = est
                            best_terms = [term for term in terms if _field_and_constant(term) and _field_and_constant(term)[0] in set(key)]
                else:
                    if key in field_constants:
                        search_key = field_constants[key]
                        rids = index_obj.search(search_key)
                        est = max(1, len(rids)) if rids else 1
                        if est < best_est:
                            best_plan = IndexSelectPlan(tx, table_name, self.mm, index_obj, search_key)
                            best_est = est
                            best_terms = [term for term in terms if _field_and_constant(term) and _field_and_constant(term)[0] == key]

            if best_plan is not None:
                plan = best_plan
                est_rows = best_est
                applied_terms.extend(best_terms)

        remaining_terms = [term for term in terms if id(term) not in {id(t) for t in applied_terms}]
        if remaining_terms:
            plan = SelectPlan(plan, _make_predicate(remaining_terms))
            est_rows = _estimate_after_terms(est_rows, table_plan.distinctValues, remaining_terms)
            applied_terms.extend(remaining_terms)

        return {
            'plan': plan,
            'est_rows': max(1, int(est_rows)),
            'applied_terms': applied_terms,
            'layout': self.mm.getLayout(tx, table_name),
            'table_plan': table_plan,
        }

    def _choose_next_table(self, remaining, current_fields, base_info, join_terms, table_fields):
        connected = [
            table_name for table_name in remaining
            if self._find_indexable_join(table_name, current_fields, join_terms, table_fields) is not None
            or self._has_join(table_name, current_fields, join_terms, table_fields)
        ]
        candidate_tables = connected if connected else list(remaining)

        best = None
        best_score = None
        for table_name in candidate_tables:
            score = base_info[table_name]['est_rows']
            if self._find_indexable_join(table_name, current_fields, join_terms, table_fields) is not None:
                score = max(1, score // 4)
            elif self._has_join(table_name, current_fields, join_terms, table_fields):
                score = max(1, score // 2)

            if best is None or score < best_score:
                best = table_name
                best_score = score
        return best

    def _has_join(self, table_name, current_fields, join_terms, table_fields):
        for term in join_terms:
            pair = _field_pair(term)
            if pair is None:
                continue
            f1, f2 = pair
            if f1 in current_fields and f2 in table_fields[table_name]:
                return True
            if f2 in current_fields and f1 in table_fields[table_name]:
                return True
        return False

    def _find_indexable_join(self, table_name, current_fields, join_terms, table_fields):
        indexes_for_table = self.indexes.get(table_name, {})
        for term in join_terms:
            pair = _field_pair(term)
            if pair is None:
                continue
            f1, f2 = pair
            if f1 in current_fields and f2 in table_fields[table_name] and f2 in indexes_for_table:
                return {'term': term, 'outer_field': f1, 'inner_field': f2, 'index': indexes_for_table[f2]}
            if f2 in current_fields and f1 in table_fields[table_name] and f1 in indexes_for_table:
                return {'term': term, 'outer_field': f2, 'inner_field': f1, 'index': indexes_for_table[f1]}
        return None

    def _attach_table(self, tx, current, current_fields, current_est, table_name, info, join_terms, table_fields, already_applied):
        newly_applied = list(info['applied_terms'])
        used_index_join = False

        join_choice = None
        if self.use_indexes:
            join_choice = self._find_indexable_join(table_name, current_fields, join_terms, table_fields)

        if join_choice is not None:
            inner_local_terms = list(info['applied_terms'])
            current = IndexJoinPlan(
                tx,
                current,
                table_name,
                self.mm,
                join_choice['index'],
                join_choice['outer_field'],
                _make_predicate(inner_local_terms),
            )
            newly_applied.append(join_choice['term'])
            used_index_join = True
        else:
            next_plan = info['plan']
            if self.reorder:
                if current_est <= info['est_rows']:
                    current = ProductPlan(current, next_plan)
                else:
                    current = ProductPlan(next_plan, current)
            else:
                current = ProductPlan(current, next_plan)

        union_fields = set(current_fields) | set(info['fields'])
        ready_join_terms = []
        for term in join_terms:
            if id(term) in already_applied or id(term) in {id(t) for t in newly_applied}:
                continue
            term_field_set = set(_term_fields(term))
            if term_field_set and term_field_set.issubset(union_fields):
                if used_index_join and id(term) == id(join_choice['term']):
                    continue
                ready_join_terms.append(term)

        if ready_join_terms:
            current = SelectPlan(current, _make_predicate(ready_join_terms))
            newly_applied.extend(ready_join_terms)

        new_est = max(1, current_est)
        if used_index_join:
            new_est = max(1, current_est)
        else:
            new_est = max(1, (current_est * info['est_rows']) // max(2, info['est_rows']))
        if ready_join_terms:
            new_est = max(1, new_est // max(2, len(ready_join_terms) + 1))

        return current, union_fields, new_est, newly_applied


# ---------------------------------------------------------------------------
# Index builder
# ---------------------------------------------------------------------------

def create_indexes(db, tx, index_defs=None, composite_index_defs=None):
    index_defs = index_defs or {}
    composite_index_defs = composite_index_defs or {}

    indexes = {}

    for table_name, fields in index_defs.items():
        indexes.setdefault(table_name, {})
        for field_name, field_type, field_length in fields:
            idx_name = f"idx_{table_name}_{field_name}"
            indexes[table_name][field_name] = BTreeIndex(tx, idx_name, field_type, field_length)

    for table_name, defs in composite_index_defs.items():
        indexes.setdefault(table_name, {})
        for field_names, field_types, field_lengths in defs:
            idx_name = "idx_{}_{}".format(table_name, "_".join(field_names))
            indexes[table_name][tuple(field_names)] = CompositeIndex(
                tx,
                idx_name,
                field_names,
                field_types,
                field_lengths,
            )

    all_tables = set(index_defs.keys()) | set(composite_index_defs.keys())
    for table_name in all_tables:
        layout = db.mm.getLayout(tx, table_name)
        ts = TableScan(tx, table_name, layout)
        try:
            while ts.nextRecord():
                rid = ts.currentRecordID()
                for key, idx in indexes.get(table_name, {}).items():
                    if isinstance(key, tuple):
                        idx.insert(tuple(ts.getVal(field_name) for field_name in key), rid)
                    else:
                        idx.insert(ts.getVal(key), rid)
        finally:
            ts.closeRecordPage()

    return indexes
