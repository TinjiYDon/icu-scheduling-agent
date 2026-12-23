"""Keep full LOS in actual simulation, charge only costs in the common window."""
from certified_policy import bind
import inspect,textwrap
import multistage_literature as base

class Window(base._Plan):
    pass
def make_plan():
    body=textwrap.dedent(inspect.getsource(base._Plan.recourse))
    term='periods = release-t if t == end-1 and not self.hifo else 1'
    assert body.count(term)==1
    context=dict(vars(base))
    exec(compile(body.replace(term,'periods = 1'),__file__,'exec'),context)
    Window.recourse=context['recourse']
    return bind(base.solve_anticipatory,_Plan=Window)
solve_window=make_plan()

