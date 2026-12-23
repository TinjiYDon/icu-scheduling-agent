"""Record pre-test provenance separately from later outputs and addenda."""
from paper_data import *
HERE=Path(__file__).parent
def inputs():
    keys=['paper_run','paper_adp','paper_hifo','paper_vanc','paper_vanc_window','paper_hifo_fixed','paper_data','paper_stats','paper_ablate','paper_speed','paper_checks','paper_lock']
    files=[HERE/(k+'.py') for k in keys]+[OUT/x for x in ['adp/icu_model.json','hifo/checks.json','adp/small.json','adp/original_evaluation.json','vanc/testdata8.txt','dev.json','devh2.jsonl','devb.jsonl','devv2.jsonl','selection.json','checks.json']]+[PLAN/p for p in ['freeze.json','scenario_grid.csv','03_综合对比实验方案.md']]
    files.append(OUT/'devv.jsonl')
    return {p.resolve().relative_to(ROOT).as_posix():sha(p) for p in files}
def verify():
    assert not sys.flags.optimize
    x=read(OUT/'lock.json')
    assert x['files']==inputs(),'Pretest files changed'
    assert all(sha(ROOT/k)==v for k,v in read(PLAN/'freeze.json')['scripts'].items())
    return x
def lock():
    import datetime
    assert not (OUT/'cohorts.json').exists() and not (OUT/'C16.json').exists()
    result=read(OUT/'checks.json')
    assert result['oracle']==1000 and result['vanc']==60 and set(result['prefix'])=={'vanc','place300_dyn4','hifo','adp'}
    assert read(OUT/'adp/icu_model.json')['training_pool_sha256']==sha(OUT/'dev.json')
    assert len(read(OUT/'hifo/checks.json')['cases'])>=21
    assert all(sha(HERE/k)==v for k,v in read(OUT/'hifo/checks.json')['sha256'].items())
    assert len(read(OUT/'selection.json')['curve'])==17 and len(grid())==624
    assert len(list((OUT/'vanc').glob('public_*.json')))==4
    files=inputs()
    metadata=dict(time=datetime.datetime.now().astimezone().isoformat(),files=files,calibration='Only devv2, devh2, devb and original risk controls. devh obsolete (mutating expression), devv tail-only diagnostic.',
       confirm='All main cells paired vs risk_face_all, published protocol gates and 20000 seed resamples, CI .025/.975. Hold out C17 until C16 main locked. ADP extra external row. HIFO uses finite scenario affine worst cost. Vanc clinical terminal charge clipped to window.',
       extra='Compare strict roster snapshots and 6-step continuations, service perturbations, CP-SAT and time limits as secondary diagnostics. Preserve nonconforming and timed-out runs. Core algorithms immutable after this file.',
       speed='Within each block serial arm order, independent scenario blocks may run concurrently with affinity. 3 repeats, 4 forecast workers. Report wall and parent CPU separately.')
    with (OUT/'lock.json').open('x',encoding='utf8') as f:json.dump(metadata,f,indent=2,ensure_ascii=False)
    verify();print('Locked before extraction',metadata['time'])
if __name__=='__main__':lock()

