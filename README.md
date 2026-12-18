# AirSDRmon

Aplicativo web local em Python para monitorar aeronaves na sua região usando um **RTL-SDR**:

- **ADS-B (1090 MHz):** mapa radar interativo em tempo real (Leaflet) com posição, altitude, velocidade, rumo, razão vertical, distância, azimute e rastro de voo.
- **Rádio VHF AM (118–137 MHz):** receptor de áudio aéreo ao vivo no navegador (Web Audio API), espectro RF (FFT), S-Meter, squelch com histerese, scanner de frequências regionais e gravação automática em `.wav`.
- **Somente dados reais:** opera diretamente com seu dongle **RTL-SDR** (ou feed TCP externo `dump1090`/`readsb`), sem qualquer dado simulado.

## Sobre 1 dongle vs 2 dongles RTL-SDR

Um único dongle RTL-SDR possui apenas um sintonizador e **não consegue receber 1090 MHz (ADS-B) e 118–137 MHz (VHF) ao mesmo tempo**.

- **Com 1 dongle (padrão):** use os botões **ADS-B 1090 MHz** e **Rádio VHF AM** no topo. O app encerra o modo anterior, libera o USB com segurança (~250 ms) e abre o novo modo. Ao ouvir VHF, as últimas aeronaves detectadas permanecem visíveis no radar.
- **Com 2 dongles:** o botão **Dual SDR** aparece automaticamente para recepção simultânea.
- **Alternativa externa:** também há suporte a feed TCP AVR/Raw (`dump1090` / `readsb`) na porta `30002`.

## Primeira vez no Windows — Driver Zadig (WinUSB)

As DLLs `librtlsdr` (RTL-SDR Blog x64) já estão instaladas em `bin\rtlsdr\`. Para o Windows permitir acesso ao dongle USB:

1. Conecte seu RTL-SDR em uma porta USB.
2. Baixe o **Zadig** em https://zadig.akeo.ie/ e abra como Administrador.
3. No menu **Options**, marque **List All Devices**.
4. Selecione **Bulk-In, Interface (Interface 0)** (ou `RTL2838UHIDIR`).
5. No seletor de driver à direita, escolha **WinUSB** e clique em **Replace Driver**.
6. Abra o AirSDRmon, clique em **Diagnóstico SDR** → **Re-escanear USB**.

## Como iniciar

Dê um duplo clique em **`start.bat`** (ou rode no terminal):

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

Depois acesse: `http://127.0.0.1:8000`

### Reinstalar / atualizar dependências e DLLs

```powershell
powershell -ExecutionPolicy Bypass -File setup_windows.ps1
```

## Recursos principais

- **Presets regionais de VHF:** São Paulo (CGH/GRU), Rio de Janeiro (SDU/GIG), Brasília, Belo Horizonte (CNF), Curitiba, Porto Alegre e Geral/Emergência (`121.500`, `123.450`).
- **Localização da antena:** configure manualmente, via GPS do navegador ou clicando direto no mapa.
- **Gravações automáticas:** toda transmissão com squelch aberto (≥ 0,5 s) é salva em `recordings/` e pode ser ouvida na aba **Gravações**.
- **Testes automatizados:**

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

## Solução de problemas

- **Nenhum dongle detectado:** confira se o cabo USB está firme e se o driver WinUSB foi aplicado via Zadig na Interface 0.
- **Erro de dispositivo ocupado (`LIBUSB_ERROR_BUSY`):** feche programas como SDR#, SDR++ ou dump1090 antes de usar o modo hardware.
- **Sem áudio no navegador:** clique em **Ativar Áudio** (os navegadores exigem interação do usuário para liberar o áudio) e ajuste o **Squelch** abaixo do sinal.
- **Pouco alcance ADS-B:** utilize uma antena sintonizada para 1090 MHz perto de janela ou em local alto e aumente o ganho ADS-B em **Localização**.
