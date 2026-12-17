// Unknown paths inside the app.
const v = new URL(import.meta.url).search;
const { html, setHTML } = await import(`../dom.js${v}`);

export default {
  title: "Not found",
  filters: [],
  poll: false,
  mount(ctx) {
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Page not found</h1></div></div>
      <p>There is no page at this address. <a href="${ctx.href("/")}" data-nav>Go to the overview</a>.</p>`);
  },
  load() { return Promise.resolve({}); },
  render() {},
};
