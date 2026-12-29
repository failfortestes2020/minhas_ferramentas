# Minhas Ferramentas

Central de ferramentas locais com interface web. Primeira ferramenta: **Downloader de vídeos e áudio** para links públicos do YouTube, TikTok e X/Twitter.

## Requisitos

- Python 3.10 ou superior
- FFmpeg e FFprobe instalados e disponíveis no PATH (necessários para MP3 e para combinar vídeo e áudio em determinados MP4)
- Conexão com a internet

## Instalação e execução (Windows PowerShell)

```powershell
git clone https://github.com/failfortestes2020/minhas_ferramentas.git
cd minhas_ferramentas
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

Abra http://127.0.0.1:8766 no navegador.

Arquivos baixados são armazenados em `downloads/`, ignorados pelo Git. A aplicação escuta somente em `127.0.0.1`, não oferece login e não deve ser exposta à internet.

## Uso

1. Cole um link de vídeo público do YouTube, TikTok ou X/Twitter.
2. Escolha MP4 ou MP3. Para MP4, selecione a qualidade máxima desejada.
3. Clique em **Baixar**. Acompanhe o status e abra a pasta `downloads` para acessar o arquivo.

O programa não contorna DRM, conteúdo privado, paywalls ou exigências de autenticação. Baixe somente conteúdo que você tenha direito de salvar e respeite as regras das plataformas.

## Estrutura

- `app.py`: servidor Flask e tarefas de download com yt-dlp.
- `templates/index.html`: interface web.
- `requirements.txt`: dependências Python.
- `downloads/`: arquivos locais, não versionados.

## Próximas ferramentas

A estrutura de navegação já reserva espaço para outras ferramentas, que serão implementadas gradualmente.
