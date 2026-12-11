import {StrictMode} from 'react';
import {createRoot} from 'react-dom/client';
// Bundled fonts: the console must work with no network (office has none).
import '@fontsource/chakra-petch/500.css';
import '@fontsource/chakra-petch/600.css';
import '@fontsource/chakra-petch/700.css';
import '@fontsource/jetbrains-mono/500.css';
import '@fontsource/jetbrains-mono/700.css';
import './hud.css';
import Console from './pages/Console';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Console />
  </StrictMode>,
);
