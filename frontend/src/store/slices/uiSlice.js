import { createSlice } from '@reduxjs/toolkit';

const uiSlice = createSlice({
  name: 'ui',
  initialState: {
    sidebarCollapsed: false,
    theme: 'light',
    // Default UI display currency = INR. Most uploaded invoices are
    // INR-denominated; users who want USD can flip the switcher in the
    // Topbar (formatMoney() handles the conversion).
    currency: 'INR',
  },
  reducers: {
    toggleSidebar(state) {
      state.sidebarCollapsed = !state.sidebarCollapsed;
    },
    setTheme(state, { payload }) {
      state.theme = payload;
    },
    setCurrency(state, { payload }) {
      state.currency = payload;
    },
  },
});

export const { toggleSidebar, setTheme, setCurrency } = uiSlice.actions;
export default uiSlice.reducer;
