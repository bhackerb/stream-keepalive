(async () => {
  const choices = document.getElementById('choices');
  const background = await browser.runtime.getBackgroundPage();
  const tab = await browser.tabs.getCurrent();
  const session = background.ipadChoices.get(tab.id);
  const stale = () => choices.textContent = 'Selection expired. Reopen from Streaming.';
  if (!session) return stale();
  session.expire = stale;
  const pair = crypto.randomUUID().replaceAll('-','').slice(-16);
  document.getElementById('code').textContent = pair;
  choices.replaceChildren();
  if (session.catalog?.length) {
    document.getElementById('gym').hidden = false;
    for (const game of session.catalog) {
      const li = document.createElement('li');
      li.textContent = game.title+' · '+game.sport+' · '+game.when+' Denver · ID '+game.id;
      document.getElementById('allowed').append(li);
    }
    const allow = document.getElementById('allow');
    allow.onclick = event => {
      if (!event.isTrusted || event.button!==0 || !navigator.userActivation.isActive ||
          document.hidden || !document.hasFocus() || event.target!==allow) return;
      session.choose(null,pair);
    };
  }
  for (const {team,stream_id} of session.games) {
    const button = document.createElement('button');
    button.textContent = 'Share to iPad · '+team+' · ID '+stream_id;
    button.onclick = event => {
      if (!event.isTrusted || event.button !== 0 || !navigator.userActivation.isActive ||
          document.hidden || !document.hasFocus() || event.target !== button) return;
      choices.textContent = 'Checking selection…';
      session.choose(stream_id, document.getElementById('paired').checked ? pair : undefined);
    };
    choices.append(button);
  }
})();
