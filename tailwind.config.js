/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./templates/**/*.html",
    "./static/spa/**/*.html",
    "./static/js/**/*.js",
  ],
  theme: {
    screens: {
      xs: "360px",
      sm: "640px",
      fold: "680px",
      md: "768px",
      lg: "1024px",
      xl: "1280px",
      "2xl": "1536px",
    },
  },
  plugins: [],
};
