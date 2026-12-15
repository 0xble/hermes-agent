import json

import pytest

from agent import redact


@pytest.mark.parametrize("template", [
    "otpauth://totp/example?secret={}&issuer=demo", "?secret={}&ok=yes",
    "setup-key: {}", "{} (authenticator)", "2FA\nAXTextField {}", "TOTP: {}",
])
@pytest.mark.parametrize("scrub", [redact.redact_sensitive_text, redact.redact_derived_text])
def test_enrollment(monkeypatch, template, scrub):
    monkeypatch.setattr(redact, "_redact_enabled", lambda: False)
    for seed in ("ABCDEFGH234567AB", "abcdefgh234567ab" * 2):
        result = scrub(json.dumps({"text": template.format(seed)}))
        assert seed not in result and "otpauth://" not in result
        assert json.loads(result)["text"] in {template.format("[REDACTED]"), "[REDACTED]", "?secret=***&ok=yes"}


def test_unrelated_text():
    from agent.redact_enrollment import redact_enrollment
    text = "ABCDEFGH234567AB " + "-" * 200 + " TOTP ABCDEFGH234567A"
    assert redact_enrollment(text) == text

@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
def test_serialized_and_grouped(monkeypatch, scrub):
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for seed in ['ABCDEFGH234567AB', 'ABCD EFGH 2345 67AB', 'ABCD-EFGH-2345-67AB']:
        result = json.loads(scrub(json.dumps({'text': f'Setup key: {seed}'})))
        assert 'ABCD' not in result['text']
        assert 'ABCD' not in scrub('TOTP ' + seed)
    for prefix in ['secret=', 'otpauth://totp/example?secret=']:
        result = json.loads(scrub(json.dumps({'text': f'"{prefix}ABCDEFGH234567AB"'})))
        assert 'ABCDEFGH' not in result['text']
    assert 'ABCDEFGH' not in json.loads(scrub(json.dumps({'text': 'secret="ABCDEFGH234567AB"'})))['text']


@pytest.mark.parametrize('flag', ['file_read', 'code_file'])
def test_source_expressions(flag):
    text = 'dict(parent.scope, **child, secret=secret) if secret == expected else None'
    result = (redact.redact_sensitive_text(text, file_read=True) if flag == 'file_read'
              else redact.redact_sensitive_text(text, code_file=True))
    assert result == text


def test_registered_value_first(monkeypatch):
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    value = 'firstpart;remainingpart'
    redact.register_vault_redaction_value(value)
    try:
        assert 'remainingpart' not in redact.redact_sensitive_text('secret=' + value)
    finally:
        redact.clear_vault_redaction_values()


@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('template', ['Setup key:\n{}', 'secret="{}"', 'secret={}', 'TOTP:\t{}',
    'Enrollment\nsecret={}', 'otpauth://totp/example?secret={}&issuer=demo'])
def test_escape_boundaries(monkeypatch, scrub, template):
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for seed in ('ABCD EFGH 2345 67AB', 'ABCDEFGH234567AB'):
        text = template.format(seed)
        for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
            assert 'ABCD' not in result and '67AB' not in result

@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('punct', ['\uff1a', '\u2014', '\u00a0'])
def test_unicode_escape_boundaries(monkeypatch, scrub, punct):
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for seed in ('ABCD EFGH 2345 67AB', 'ABCDEFGH234567AB'):
        serialized = json.dumps({'text': f'TOTP{punct}{seed}'})
        result = scrub(serialized)
        assert json.loads(result)['text'] == f'TOTP{punct}[REDACTED]'


@pytest.mark.parametrize('flag', ['file_read', 'code_file'])
def test_long_source_identifier(flag):
    text = 'dict(secret=authenticationToken, other=1)'
    result = (redact.redact_sensitive_text(text, file_read=True) if flag == 'file_read'
              else redact.redact_sensitive_text(text, code_file=True))
    assert result == text


@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('text', ['Setup key: ABCD EFGH 2345 67AB here', 'TOTP abcd efgh 2345 67ab then',
                                  'Setup key: AbCdEfGh234567Ab', 'secret="AbCdEfGh234567Ab"'])
def test_seed_beside_prose(monkeypatch, scrub, text):
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
        assert not any(part in result for part in ('EFGH', 'efgh', 'EfGh')), result


@pytest.mark.parametrize('flag', ['file_read', 'code_file'])
@pytest.mark.parametrize('text', ['dict(secret=getauthenticationtoken())', 'x = dict(secret=tokenstoreinstance.value)',
                                  'call(secret=lookupsecretsbyname[key])'])
def test_single_case_source_expressions(flag, text):
    assert redact.redact_sensitive_text(text, **{flag: True}) == text


@pytest.mark.parametrize('flag', ['file_read', 'code_file'])
def test_source_literals_still_masked(flag):
    for text in ('secret="abcdefgh234567ab"', 'secret=ABCDEFGH234567AB', 'TOTP: abcdefgh234567ab'):
        assert 'efgh' not in redact.redact_sensitive_text(text, **{flag: True}).lower()

@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('text', ['TOTP: AbCdEfGh234567Ab', '2FA AbCdEfGh234567Ab', 'authenticator AbCd EfGh 2345 67Ab',
                                  'TOTP secret: AbCdEfGh234567Ab'])
def test_mixed_case_contextual_seed(monkeypatch, scrub, text):
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
        assert 'EfGh' not in result and '67Ab' not in result, result


@pytest.mark.parametrize('flag', ['file_read', 'code_file'])
@pytest.mark.parametrize('text', ['dict(totp_secret=authenticationtoken)', 'totp = dict(secret=authenticationtoken)',
                                  'totp_seed = loadAuthenticatorSecretValue', 'TOTP uses authenticationTokenValue'])
def test_contextual_source_identifiers(flag, text):
    result = (redact.redact_sensitive_text(text, file_read=True) if flag == 'file_read'
              else redact.redact_sensitive_text(text, code_file=True))
    assert result == text

@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('text', ['TOTP: AbCdEfGhIjKlMnOp', 'secret=AbCdEfGh234567Ab', 'secret=abcdefgh234567ab',
                                  'Setup key: ABCD EFGH 2345 67AB cDeF',
                                  'otpauth://totp/x?secret=ABCD EFGH 2345 67AB cDeF'])
def test_round6_seed_shapes(monkeypatch, scrub, text):
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
        assert not any(part in result for part in ('EfGh', 'efgh', 'EFGH', 'cDeF', 'MnOp')), result


def test_round6_frame_cue():
    from agent.redact_enrollment import enrollment_frame
    assert enrollment_frame('TOTP: AbCdEfGhIjKlMnOp') and enrollment_frame('secret=AbCdEfGh234567Ab')


@pytest.mark.parametrize('flag', ['file_read', 'code_file'])
@pytest.mark.parametrize('text', ['dict(totp_secret=AUTHENTICATIONTOKEN)', 'dict(secret=AUTHENTICATIONTOKEN)',
                                  'TOTP = AUTHENTICATIONTOKENVALUE'])
def test_uppercase_source_identifiers(flag, text):
    assert redact.redact_sensitive_text(text, **{flag: True}) == text


@pytest.mark.parametrize('flag', ['file_read', 'code_file'])
def test_lowercase_digit_seed_in_source(flag):
    assert 'efgh' not in redact.redact_sensitive_text('secret=abcdefgh234567ab', **{flag: True})


@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('text', ['TOTP: ABCDEFGH234567AB[1]', 'Setup key: ABCDEFGH234567AB(see note)',
                                  'secret=ABCDEFGH234567AB.', 'authenticator ABCDEFGH234567AB.Next'])
def test_prose_punctuation_ends_seed(monkeypatch, scrub, text):
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
        assert 'EFGH' not in result, result


def test_prose_punctuation_frame_cue():
    from agent.redact_enrollment import enrollment_frame
    assert enrollment_frame('TOTP: ABCDEFGH234567AB[1]')

@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('text', ['TOTP: _{}_', 'Setup key: *_{}_*', '2FA __{}__'])
def test_markdown_emphasis(monkeypatch, scrub, text):
    from agent.redact_enrollment import enrollment_frame
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    seed = 'ABCDEFGH234567AB'
    for result in (scrub(text.format(seed)), json.loads(scrub(json.dumps({'text': text.format(seed)})))['text']):
        assert seed not in result
    assert enrollment_frame(text.format(seed))


@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('space', ['\u00a0', '\n', '\u2009', '\t'])
def test_separator_within_setup_key(monkeypatch, scrub, space):
    from agent.redact_enrollment import enrollment_frame
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    seed = 'ABCDEFGH234567AB'
    text = f'Setup{space}key: {seed}'
    for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
        assert seed not in result
    assert enrollment_frame(text) and enrollment_frame(json.dumps(text))


@pytest.mark.parametrize('flag', ['file_read', 'code_file'])
def test_source_underscore_identifier(flag):
    text = 'x = TOTP_ABCDEFGH234567AB_suffix'
    result = (redact.redact_sensitive_text(text, file_read=True) if flag == 'file_read'
              else redact.redact_sensitive_text(text, code_file=True))
    assert result == text


@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('text', ['TOTP: ABCD\u00a0EFGH\u00a02345\u00a067AB', 'TOTP: ABCD EFGH\n2345 67AB',
                                  'TOTP: ABCD\u2009EFGH\u20092345\u200967AB',
                                  'secret="ABCD\u00a0EFGH\u00a02345\u00a067AB"'])
def test_unicode_grouped_seed(monkeypatch, scrub, text):
    from agent.redact_enrollment import enrollment_frame
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
        assert not any(part in result for part in ('EFGH', '2345', '67AB')), result
    assert enrollment_frame(text) and enrollment_frame(json.dumps(text))


@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('text', ['secret=\nABCDEFGH234567AB', 'secret=\u00a0ABCDEFGH234567AB',
                                  'secret\u00a0=\u00a0ABCDEFGH234567AB'])
def test_unicode_space_around_assignment(monkeypatch, scrub, text):
    from agent.redact_enrollment import enrollment_frame
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
        assert 'EFGH' not in result, result
    assert enrollment_frame(text) and enrollment_frame(json.dumps(text))


@pytest.mark.parametrize('scrub', [redact.redact_sensitive_text, redact.redact_derived_text])
@pytest.mark.parametrize('text', ['TOTP: ABCD EFGH\n    2345 67AB', 'TOTP: ABCD EFGH\u20282345 67AB',
                                  'Setup key: ABCD  EFGH\r\n\t\t2345    67AB'])
def test_indented_grouped_seed(monkeypatch, scrub, text):
    from agent.redact_enrollment import enrollment_frame
    monkeypatch.setattr(redact, '_redact_enabled', lambda: False)
    for result in (scrub(text), json.loads(scrub(json.dumps({'text': text})))['text']):
        assert not any(part in result for part in ('EFGH', '2345', '67AB')), result
    assert enrollment_frame(text) and enrollment_frame(json.dumps(text))
