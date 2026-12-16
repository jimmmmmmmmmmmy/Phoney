"""A carrier choice selects the matching browser transport before dialing."""

from support.dashboard_dialer_ui import SDK_BROWSER_SETUP, run_dialer


def test_telnyx_default_uses_pcm_browser_and_user_choice_routes_next_call_to_twilio():
    run_dialer(r'''
assert.equal($('dialer-provider').value,'telnyx');
$('dialer-provider').value='twilio';$('dialer-provider').dispatch('change');
window.dispatch('focus');await settle();
assert.equal($('dialer-provider').value,'twilio');
$('dialer-button').click();dial(destination);await submit('dialer-call-form');
assert.equal(preparedOptions[0].transport,'twilio-voice-sdk');
assert.equal(JSON.parse(outbound()[0].body).provider,'twilio');
''', before=SDK_BROWSER_SETUP + r'''
callingConfig.providers=[{id:'twilio',label:'Twilio'},{id:'telnyx',label:'Telnyx'}];
callingConfig.default_provider='telnyx';
''')


def test_telnyx_uses_pcm_transport_instead_of_twilio_sdk():
    run_dialer(r'''
assert.equal($('dialer-provider').value,'telnyx');
$('dialer-button').click();dial(destination);await submit('dialer-call-form');
assert.equal(preparedOptions[0].transport,'legacy');
assert.deepEqual(JSON.parse(outbound()[0].body),{to:destination,goal:'',provider:'telnyx',browser_audio:true});
''', before=SDK_BROWSER_SETUP + r'''
callingConfig.providers=[{id:'twilio',label:'Twilio'},{id:'telnyx',label:'Telnyx'}];
callingConfig.default_provider='telnyx';
''')
