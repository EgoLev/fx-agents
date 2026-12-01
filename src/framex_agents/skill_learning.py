"""Trace-derived guidance proposals, isolated trials and reviewed version activation.

The local operator is the trust boundary. Reviews are assertions, not an
independent quality benchmark. Guide text is always data, never executable code.
"""
import hashlib
import json
from pathlib import Path
import time

from framex import Client
from framex.tools import literal
from . import skills
from .runtime import encode, transaction

POLICY = Path(__file__).parent / 'policies/skill-learning.fx'
OPERATIONS = {
    '_praxis_read': ('workspace.read', 'Read the selected input files before drawing conclusions.'),
    '_praxis_stat': ('workspace.read', 'Inspect file metadata when existence or version is relevant.'),
    '_praxis_list': ('workspace.read', 'Inspect the authorized workspace before choosing a file.'),
    '_praxis_write': ('workspace.create', 'Create the requested output only with a fresh creation grant; never silently overwrite.'),
}
CONTROL = {'_praxis_plan', '_praxis_audit', '_praxis_outputs', '_praxis_feedback', '_praxis_skill', '_praxis_verify'}


def install(db):
    db.executescript('''
      CREATE TABLE IF NOT EXISTS skill_candidates (
        name TEXT, version TEXT, package_sha256 TEXT NOT NULL, source_task TEXT NOT NULL,
        source_sha256 TEXT NOT NULL, proposal TEXT NOT NULL, PRIMARY KEY(name,version));
      CREATE TABLE IF NOT EXISTS skill_trials (
        task TEXT PRIMARY KEY, name TEXT NOT NULL, version TEXT NOT NULL, package_sha256 TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS skill_reviews (
        seq INTEGER PRIMARY KEY, name TEXT, version TEXT, task TEXT, accepted INTEGER NOT NULL,
        note TEXT NOT NULL, task_sha256 TEXT NOT NULL, review_sha256 TEXT UNIQUE NOT NULL, created REAL);
      CREATE TABLE IF NOT EXISTS skill_promotions (
        fingerprint TEXT PRIMARY KEY, evidence TEXT NOT NULL, created REAL);
    ''')


def evidence(db, task):
    row = db.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
    config_row = db.execute('SELECT config FROM assistant_tasks WHERE task=?', (task,)).fetchone()
    if row is None or config_row is None:
        raise ValueError('learning requires an existing assistant task')
    config = json.loads(config_row[0])
    calls = [dict(call) for call in db.execute('SELECT * FROM calls WHERE task=? ORDER BY rowid', (task,))]
    final = db.execute("SELECT payload FROM events WHERE task=? AND kind='assistant_result' ORDER BY seq DESC LIMIT 1", (task,)).fetchone()
    final = json.loads(final[0]) if final else {}
    stable = hashlib.sha256(row['source'].encode()).hexdigest() == row['source_hash'] and f'assistantConfig[sha256 -> "{skills.fingerprint(config)}"].' in row['source']
    record = {'task': task, 'goal': row['goal'], 'source_sha256': row['source_hash'], 'engine_sha256': row['engine_hash'],
              'config_sha256': skills.fingerprint(config), 'calls_sha256': skills.fingerprint(calls), 'result': final}
    work, unsupported = [], []
    for call in calls:
        request = json.loads(call['request'])
        reply = json.loads(call['reply']) if call['reply'] else {}
        if request['tool'] in OPERATIONS and reply.get('ok') is True:
            work.append(request['tool'])
        elif request['tool'] not in CONTROL and reply.get('ok') is True:
            unsupported.append(request['tool'])
    return {'record': record, 'sha256': skills.fingerprint(record), 'config': config, 'calls': calls,
            'complete': final.get('status') == 'completed', 'settled': bool(final) and all(call['reply'] for call in calls),
            'stable': stable, 'work': list(dict.fromkeys(work)), 'unsupported': unsupported}


def project(binary, observations, goal):
    program = POLICY.read_text() + '\ncandidate[' + '; '.join(f'learning#{key} -> {literal(value)}' for key, value in observations.items()) + '].\n'
    with Client(binary, request_timeout=5) as client:
        client.load(program)
        query = f'candidate[learning#{goal} -> true]'
        allowed = client.query(query)['status'] == 'true'
        return {'allowed': allowed, 'program': program, 'program_sha256': skills.fingerprint(program),
                'engine_sha256': hashlib.sha256(Path(binary).read_bytes()).hexdigest(), 'proof': client.explain(query)}


def measurements(source):
    return {'sourceComplete': source['complete'], 'sourceSettled': source['settled'],
            'sourceStable': source['stable'], 'supportedWork': bool(source['work']) and not source['unsupported']}


def propose(db, binary, task, name, version, guide=None):
    with transaction(db):
        source = evidence(db, task)
        proof = project(binary, measurements(source), 'proposable')
        if not proof['allowed']:
            raise ValueError('native policy requires completed, settled work with a supported recorded operation')
        work = source['work']
        mode = 'files' if any(tool in work for tool in ('_praxis_write', '_praxis_edit')) else 'answer'
        descriptor = {'format': skills.FORMAT, 'name': name, 'version': version,
                      'description': 'Draft guidance from a completed ' + mode + ' workflow; check applicability before selecting.',
                      'requires': sorted({OPERATIONS[tool][0] for tool in work}), 'completion_mode': mode,
                      'checks': [check for tool, check in [('_praxis_read', 'source_read'), ('_praxis_stat', 'metadata_inspected')] if tool in work]}
        supplied = guide is not None
        guide = guide if supplied else ('Check that this procedure fits the current request. It grants no permissions.\n\n' +
                '\n'.join(str(index + 1) + '. ' + OPERATIONS[tool][1] for index, tool in enumerate(work)) +
                '\n\nPreserve missing facts and disagreements. Report only effects with matching receipts. Ask when necessary.\n')
        package = skills.validate(descriptor, guide)
        previous = db.execute('SELECT * FROM skill_candidates WHERE name=? AND version=?', (name, version)).fetchone()
        if previous:
            if previous['package_sha256'] != package['sha256'] or previous['source_sha256'] != source['sha256']:
                raise ValueError('candidate version is immutable')
            return json.loads(previous['proposal'])
        if db.execute('SELECT 1 FROM skill_versions WHERE name=? AND version=?', (name, version)).fetchone():
            raise ValueError('publish a new candidate version; existing packages are immutable')
        proposal = {'package': package, 'source': source['record'], 'source_sha256': source['sha256'],
                    'origin': 'operator-supplied revision' if supplied else 'trace-derived draft', 'native': proof,
                    'status': 'inactive proposal; semantic review and variation trials required'}
        db.execute('INSERT INTO skill_versions VALUES(?,?,?,?,?)', (name, version, encode(package), package['sha256'], time.time()))
        db.execute('INSERT INTO skill_candidates VALUES(?,?,?,?,?,?)', (name, version, package['sha256'], task, source['sha256'], encode(proposal)))
        return proposal


def candidate(db, name, version):
    row = db.execute('SELECT * FROM skill_candidates WHERE name=? AND version=?', (name, version)).fetchone()
    package = skills.get(db, name, version)
    if row is None or row['package_sha256'] != package['sha256']:
        raise ValueError('unknown or altered guidance candidate')
    return row, package


def trial(db, binary, name, version, request, workspace, *, allow_write=False, fixture=None):
    from .assistant import create_assistant
    with transaction(db):
        row, package = candidate(db, name, version)
        if db.execute('SELECT COUNT(*) FROM skill_trials WHERE name=? AND version=?', (name, version)).fetchone()[0] >= 32:
            raise ValueError('candidate is limited to 32 recorded trials')
        source = evidence(db, row['source_task'])
        if source['record']['goal'] == request:
            raise ValueError('trial requires a new variation request')
        source_workspace = db.execute('SELECT workspace FROM tasks WHERE id=?', (row['source_task'],)).fetchone()[0]
        root, old = Path(workspace).resolve(strict=True), Path(source_workspace).resolve(strict=True)
        if root.is_relative_to(old) or old.is_relative_to(root):
            raise ValueError('trial workspace must be separate from the source workspace')
        binding = skills.bind(db, []) | {'packages': [package]}
        task = create_assistant(db, request, binary, workspace, skill_binding=binding, skill_names=[name],
                                fixture=fixture, allow_write=allow_write)
        db.execute('INSERT INTO skill_trials VALUES(?,?,?,?)', (task, name, version, package['sha256']))
        return task


def review(db, name, version, task, accepted, note):
    if type(accepted) is not bool or not isinstance(note, str) or not note.strip() or len(note.encode()) > 4000:
        raise ValueError('review requires an explicit decision and a nonempty note up to 4000 bytes')
    with transaction(db):
        _, package = candidate(db, name, version)
        row = db.execute('SELECT * FROM skill_trials WHERE task=? AND name=? AND version=?', (task, name, version)).fetchone()
        if row is None or row['package_sha256'] != package['sha256']:
            raise ValueError('review requires a recorded trial of this candidate')
        observed = evidence(db, task)
        record = {'name': name, 'version': version, 'task': task, 'accepted': accepted, 'note': note, 'task_sha256': observed['sha256']}
        sha = skills.fingerprint(record)
        db.execute('INSERT OR IGNORE INTO skill_reviews(name,version,task,accepted,note,task_sha256,review_sha256,created) VALUES(?,?,?,?,?,?,?,?)',
                   (name, version, task, accepted, note, observed['sha256'], sha, time.time()))
        return record | {'sha256': sha, 'scope': 'Local operator assertion; not independent semantic qualification.'}


def promote(db, binary, name, version, expected, package_sha256):
    with transaction(db):
        db.execute('UPDATE skill_candidates SET name=name WHERE name=? AND version=?', (name, version))  # acquire SQLite writer before CAS
        row, package = candidate(db, name, version)
        source = evidence(db, row['source_task'])
        reviews = list(db.execute('SELECT r.* FROM skill_reviews r WHERE name=? AND version=? AND seq=(SELECT MAX(n.seq) FROM skill_reviews n WHERE n.name=r.name AND n.version=r.version AND n.task=r.task) ORDER BY task', (name, version)))
        if len(reviews) > 32:
            raise ValueError('candidate review set exceeds 32 trials')
        observed = [evidence(db, item['task']) for item in reviews]
        active = db.execute('SELECT * FROM skill_activations WHERE name=? ORDER BY seq DESC LIMIT 1', (name,)).fetchone()
        selected = [package['sha256'] == p['sha256'] for trial in observed for p in trial['config'].get('skills', {}).get('packages', []) if p['descriptor']['name'] == name]
        used = all(name in skills.selected(trial['config'], trial['calls']) for trial in observed)
        facts = measurements(source) | {'sourceStable': source['stable'] and source['sha256'] == row['source_sha256'],
            'reviewCount': len(reviews), 'reviewsAccepted': all(bool(item['accepted']) for item in reviews),
            'trialsStable': all(trial['stable'] and trial['sha256'] == item['task_sha256'] for trial, item in zip(observed, reviews)),
            'trialsCompleted': all(trial['complete'] and trial['settled'] for trial in observed),
            'guidanceSelected': used and len(selected) == len(observed) and all(selected),
            'varied': len({trial['record']['goal'] for trial in observed} | {source['record']['goal']}) == len(observed) + 1,
            'expectedCurrent': expected == (active['sha256'] if active else 'none'), 'exactPackage': package_sha256 == package['sha256']}
        identity = skills.fingerprint([name, version, expected, package_sha256, [item['review_sha256'] for item in reviews]])
        prior = db.execute('SELECT evidence FROM skill_promotions WHERE fingerprint=?', (identity,)).fetchone()
        if prior:
            return json.loads(prior[0]) | {'historical_replay': True, 'current_version': active['version'] if active else None}
        native = project(binary, facts, 'activatable')
        if not native['allowed']:
            raise ValueError('candidate activation denied: review three completed distinct trials with selected guidance, unchanged evidence and the exact current/package hashes')
        result = {'name': name, 'active_version': version, 'sha256': package['sha256'], 'native': native,
                  'scope': 'New tasks only; grants no capabilities. Reviews are local operator assertions.'}
        db.execute('INSERT INTO skill_activations(name,version,sha256,created) VALUES(?,?,?,?)', (name, version, package['sha256'], time.time()))
        db.execute('INSERT INTO skill_promotions VALUES(?,?,?)', (identity, encode(result), time.time()))
        return result
