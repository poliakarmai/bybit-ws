"""Страж: `adjustments` в суточном self-learn блоке инициализируется ДО ветки с journal.

Дефект (29.12.2026): `adjustments` присваивался только внутри `if journal and 'error' not in
journal:` (строка с `_apply_insights`), а читался позже на `if adjustments:` (save_params_version)
в том же try. При пустом journal/ошибке (частый случай — «Нет закрытых сделок в trade_history»)
суточный блок падал: `UnboundLocalError: cannot access local variable 'adjustments'`,
и версионирование параметров (save_params_version) пропускалось.
"""
import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'main_async.py'


def test_adjustments_initialized_before_journal_branch():
    src = SRC.read_text(encoding='utf-8')
    tree = ast.parse(src)
    loop = next(
        (n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == 'async_main_loop'),
        None,
    )
    assert loop is not None, 'async_main_loop не найден — тест устарел'

    assigned = []
    for node in ast.walk(loop):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == 'adjustments':
                    assigned.append(node.lineno)
    assert len(assigned) >= 2, f'ожидались init + присваивание в ветке, найдено: {assigned}'

    init_line = min(assigned)
    apply_line = next(
        (n.lineno for n in ast.walk(loop)
         if isinstance(n, ast.Assign)
         and any(isinstance(t, ast.Name) and t.id == 'adjustments' for t in n.targets)
         and n.lineno != init_line),
        None,
    )
    assert apply_line is not None

    # `if journal and 'error' not in journal:` — ветка, внутри которой adjustments
    # раньше присваивался; init обязан стоять ДО её проверки.
    def _mentions_error(test) -> bool:
        for v in ast.walk(test):
            if isinstance(v, ast.Constant) and v.value == 'error':
                return True
            if isinstance(v, ast.Name) and v.id == 'error':
                return True
        return False

    branch_line = next(
        (n.lineno for n in ast.walk(loop)
         if isinstance(n, ast.If) and n.lineno < apply_line and _mentions_error(n.test)),
        None,
    )
    assert branch_line is not None, 'ветка if journal ... error ... не найдена (код переписан?)'
    assert init_line < branch_line, (
        f'adjustments не инициализирован до ветки journal: init={init_line}, branch={branch_line}'
    )


def test_apply_insights_not_reached_when_journal_empty():
    """Логическая репродукция сценария: при пустом journal adjustments остаётся None."""
    adjustments = None
    journal = None
    if journal and 'error' not in journal:
        adjustments = {'x': 1}
    assert adjustments is None  # try-блок дойдёт до `if adjustments:` без UnboundLocalError
