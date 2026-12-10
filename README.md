# Cross Bot v3.0.0

Bot standalone com interface gráfica para compra e venda automática de GameTokens contra ONEUSD na rede CROSS (`onechain.nexus`).

## Funcionalidades
- **Compra e venda independentes** por preço-alvo ou **modo ciclo**.
- **Análise de mercado (24h):** identifica faixas de preço e carteiras com comportamento repetitivo.
- **Segurança:** armazenamento opcional da chave privada em keystore criptografado com senha (padrão Ethereum).
- **Notificações:** alertas sonoros e via Webhook do Discord.

## Taxa de serviço
Uma taxa de **3%** (calculada em ONEUSD) é aplicada em cada operação executada e exibida diretamente no log do aplicativo.

## Como rodar pelo código-fonte
```bash
pip install -r requirements.txt
python cromx_bot_v1.py
```
