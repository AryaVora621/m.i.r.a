import pytest
from listener_plugins.intent_camera import CameraIntent, SPEC
from mirakit.testkit import run_plugin_contract


@pytest.mark.parametrize('text,op', [('camera off', 'off'), ('stop looking', 'off'), ('Camera on!', 'on'),
                                    ('look at this', 'look'), ('what am I holding', 'holding'),
                                    ('check the print', 'print'), ('start the printer', None)])
def test_phrases(text, op):
    intent = CameraIntent(dispatch=lambda key: 'verified ' + key)
    assert intent.match(text) == op
    if op:
        assert intent.handle(op) == 'verified ' + op


def test_new_plugin_contract_directly():
    # Registry belongs to W0; existing contract test has an exact fixed registry list.
    run_plugin_contract(SPEC)


def test_controls_fail_closed_without_llm_fallback():
    intent = CameraIntent()
    assert intent.match('stop looking') == 'off'
    assert intent.handle('off') == 'Camera controls are not connected.'
