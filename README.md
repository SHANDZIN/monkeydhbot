# 🐵 MonkeyDhBot

Sistema multifuncional para Telegram com arquitetura modular, focado em performance e entretenimento.

## 🚀 Módulos do Sistema

* **`main.py`**: Orquestrador central que gerencia os handlers, comandos de status e a manutenção automática do sistema.
* **`youtube.py`**: Motor de busca e download (áudio/vídeo) com processamento **VBR (High Fidelity)** e aceleração via aria2c.
* **`kang.py`**: Utilitário para roubar e converter figurinhas estáticas ou em vídeo (WebM).
* **`forca.py`**: Jogo da forca totalmente interativo via botões inline, com suporte a múltiplas sessões.

## 🛠️ Pré-requisitos

Para que todos os módulos operem corretamente, o ambiente deve possuir:

* **Python 3.10+**
* **FFmpeg**: Essencial para a otimização de áudio VBR e conversão de stickers.
* **aria2c**: Utilizado para acelerar o download de mídias pesadas.

## 📦 Como Instalar

1. **Dependências**: Instale os pacotes Python necessários com `pip install -r requirements.txt`.
2. **Configuração**: Insira os seus dados no arquivo `.env`.
3. **Execução**: Inicie o sistema com o comando `python main.py`.

## 📜 Créditos

Desenvolvido com o auxílio de:
* **Gemini (Google)**
* **ChatGPT (OpenAI)**

