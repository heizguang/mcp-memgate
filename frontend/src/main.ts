import { createApp } from "vue";
import { createPinia } from "pinia";
import { ElLoading } from "element-plus";
import "element-plus/theme-chalk/base.css";
import "element-plus/theme-chalk/dark/css-vars.css";
import "element-plus/theme-chalk/el-message.css";
import "element-plus/theme-chalk/el-message-box.css";
import "element-plus/theme-chalk/el-loading.css";
import {
  ChatDotRound,
  Collection,
  CopyDocument,
  DocumentChecked,
  Download,
  Expand,
  Monitor,
  Moon,
  Refresh,
  Stamp,
  Sunny,
} from "@element-plus/icons-vue";

import App from "./App.vue";
import router from "./router";
import "./style.css";

const app = createApp(App);

app.use(createPinia());
app.use(router);
app.use(ElLoading);

// 仅按需注册控制台实际使用的少量图标，避免打包全量 290+ SVG 图标集
const USED_ICONS = {
  ChatDotRound,
  Collection,
  CopyDocument,
  DocumentChecked,
  Download,
  Expand,
  Monitor,
  Moon,
  Refresh,
  Stamp,
  Sunny,
};

for (const [name, comp] of Object.entries(USED_ICONS)) {
  app.component(name, comp);
}

app.mount("#app");
