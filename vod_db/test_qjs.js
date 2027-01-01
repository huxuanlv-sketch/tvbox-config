
function init(ext) {
  return "ok";
}
function homeContent(filter) {
  var obj = {
    class: [
      {type_id: "m", type_name: "电影"},
      {type_id: "t", type_name: "连续剧"},
      {type_id: "v", type_name: "综艺"}
    ],
    list: [
      {vod_id: "1", vod_name: "JS测试-你好世界", vod_pic: "https://gh-proxy.com/https://raw.githubusercontent.com/huxuanlv-sketch/tvbox-config/main/posters_test.jpg", vod_remarks: "豆瓣 9.1"},
      {vod_id: "2", vod_name: "JS测试-第二张海报", vod_pic: "https://gh-proxy.com/https://raw.githubusercontent.com/huxuanlv-sketch/tvbox-config/main/posters_test.jpg", vod_remarks: "豆瓣 8.8"}
    ]
  };
  return JSON.stringify(obj);
}
function categoryContent(tid, pg, filter, extend) {
  var obj = {
    page: 1, pagecount: 1, limit: 20, total: 2,
    list: [
      {vod_id: "1", vod_name: "分类" + tid + "-甲", vod_pic: "https://gh-proxy.com/https://raw.githubusercontent.com/huxuanlv-sketch/tvbox-config/main/posters_test.jpg", vod_remarks: "豆瓣 8.5"},
      {vod_id: "2", vod_name: "分类" + tid + "-乙", vod_pic: "https://gh-proxy.com/https://raw.githubusercontent.com/huxuanlv-sketch/tvbox-config/main/posters_test.jpg", vod_remarks: "豆瓣 8.0"}
    ]
  };
  return JSON.stringify(obj);
}
function detailContent(ids) {
  var obj = {list: [{vod_id: "1", vod_name: "测试详情", vod_pic: "", vod_play_from: "测试线路", vod_play_url: "正片$https://vod1.maowushi.com/20261210/3z9uGhGl/index.m3u8"}]};
  return JSON.stringify(obj);
}
function playerContent(flag, id, vipFlags) {
  return JSON.stringify({parse: 0, playUrl: "", url: id, header: {"User-Agent": "ExoPlayerLib/2.19.1"}});
}
function searchContent(key, quick) {
  return JSON.stringify({list: []});
}
