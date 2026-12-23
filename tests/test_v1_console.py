"""The UI contract never passes arbitrary arguments or paths to the worker."""
import pytest
from application import v1_console as app

def test_pairing_and_units():
    rows = []
    for j in (1,2):
        for m in app.METHODS:
            rows.append(dict(id=f'main_730100{j}_40_high_equal', block='main', method=m,
                seed=str(7301000+j), beds='40', level='high',layout='equal',digest=f'd{j}',
                **{k: str(j/10) for k in app.FIELDS}))
    book=app.aggregate(rows)
    assert book['groups']['main:0:all']['n']==2
    assert book['groups']['main:40:high']['values'][app.MAIN]['matching_rate']==pytest.approx(.15)
    rows[-1]['digest']='wrong'
    with pytest.raises(ValueError): app.aggregate(rows)
    with pytest.raises(ValueError): app.aggregate(rows[:-1])

@pytest.mark.parametrize('scenario,method', [
    ('../../old',app.MAIN), (app.DEFAULT,'--help'),('main_0000000_40_high_equal',app.MAIN)])
def test_allow_list(scenario,method):
    with pytest.raises(ValueError):app.solve(scenario,method,choices={app.DEFAULT},archive=True)

@pytest.mark.parametrize('field', ['assignment','moves','waiting','departures'])
def test_bad_frame_rejected(field):
    frame={'t':0,'assignment':{'P01':'1'},'arrivals':['P01'],'admissions':['P01'],'departures':[],
           'moves':[],'waiting':[],'patients':{'P01':dict(score=2,initial_score=2,arrival=0,zone='CCU')},'forecast':[]}
    app.check_frame(frame,{},set(),{'1':'CCU'})
    frame[field]={'P01':'3'} if field=='assignment' else ['P01']
    with pytest.raises(ValueError):app.check_frame(frame,{},set(),{'1':'CCU'})

def test_optional_real_results():
    if not (app.RESULTS/'paired_scenarios.csv').exists():pytest.skip('Local research results absent')
    data = app.evidence(include_pairs=True)
    assert len(data['cases'])==288
    assert len(data['methods']) == 10
    assert sum(map(len, data['pairs'].values())) == 2880
    assert data['groups']['replication:0:all']['n']==96
    assert data['groups']['main:0:all']['values'][app.MAIN]['moves_per_100_patient_days']==pytest.approx(6.14537,abs=1e-5)
    assert data['speed']['speed']['single']['ratio']==pytest.approx(1.8885,abs=1e-4)
    # Intervals for relative reductions use percent, with ratio bounds reversed.
    assert data['ci']['main']['current_high_move_rate']==pytest.approx([2.72, 9.99],abs=.005)
    assert data['ci']['replication']['current_high_move_rate']==pytest.approx([1.44, 9.79],abs=.005)
    assert data['ci']['main']['moves_per_100_patient_days']==pytest.approx([-.07346, 3.18814],abs=1e-5)
    assert data['ci']['main']['current_high_matching_rate']==pytest.approx([-.00805653, -.00131159],abs=1e-7)
