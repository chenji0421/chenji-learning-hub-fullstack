import React from "react";
import { createRoot } from "react-dom/client";
import App from "./App.jsx";
import "katex/dist/katex.min.css";
import "./styles.css";
import "./styles-v170.css";
import "./styles-v180.css";
import "./styles-v181.css";

createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
);
