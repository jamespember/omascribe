/** What outlives a page. */
export const state = {
  recording: null, // { id, started, stopping, live, silence } while recording
  live: [], // live transcript lines of the current recording
  liveStatus: "",
  query: "",
  homeScroll: 0,
  lastOpened: null,
};
