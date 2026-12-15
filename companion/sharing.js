const permission = {data_collection:['websiteContent']};
async function refresh() {
  const allowed = await browser.permissions.contains(permission);
  document.getElementById('consent').disabled = allowed;
  document.getElementById('state').textContent = allowed ?
    'Allowed. Revoke website content in Firefox add-on permissions.' : 'Sharing disabled.';
}
document.getElementById('consent').onclick = async () => {
  await browser.permissions.request(permission);
  await refresh();
};
refresh();
