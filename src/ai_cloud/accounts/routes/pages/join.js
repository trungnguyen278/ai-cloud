// SPDX-License-Identifier: MIT
// The invitation's code is the link's fragment (the app API, Invitations, invitation_code). It goes
// into the app's own link, which opens when the person presses it, and nowhere else.
const CODE = /^#[A-Za-z0-9_-]{43}$/;
const open = document.getElementById("open");
const invitation = document.getElementById("invitation");
const noInvitation = document.getElementById("no-invitation");

function show() {
  const invited = CODE.test(location.hash);
  if (invited) open.href = open.dataset.appLink + location.hash;
  open.hidden = !invited;
  invitation.hidden = !invited;
  noInvitation.hidden = invited;
  document.title = document.querySelector("main:not([hidden]) h1").textContent;
}

// Another invitation's link, opened in the same tab, changes the fragment without a new page.
addEventListener("hashchange", show);
show();
