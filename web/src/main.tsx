import { ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import App from './App';
import './styles.css';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ConfigProvider locale={zhCN} theme={{
      token: { colorPrimary: '#2c5d34', colorText: '#181c18', borderRadius: 8, fontFamily: 'inherit' },
    }}>
      <App />
    </ConfigProvider>
  </StrictMode>,
);
