import os
import re
import shutil
import unicodedata
import uuid
from urllib.parse import quote
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'clickstudio-chave-padrao-2026')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///clickstudio.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50MB para vídeos

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOTOS = os.path.join(BASE_DIR, 'static', 'uploads', 'fotos')
UPLOAD_VIDEOS = os.path.join(BASE_DIR, 'static', 'uploads', 'videos')
BACKUP_DIR = os.path.join(BASE_DIR, 'backups')

os.makedirs(UPLOAD_FOTOS, exist_ok=True)
os.makedirs(UPLOAD_VIDEOS, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)

ALLOWED_IMAGES = {'png', 'jpg', 'jpeg', 'webp'}
ALLOWED_VIDEOS = {'mp4', 'mov', 'webm'}
HORARIOS_PADRAO = ['09:00', '10:30', '13:00', '14:30', '16:00', '17:30', '19:00']
PRECO_MENSAL_SAAS = 'R$ 69,90'
DIAS_TESTE_GRATIS = 10

NOMES_DIAS_SEMANA = {
    0: 'segunda-feira',
    1: 'terça-feira',
    2: 'quarta-feira',
    3: 'quinta-feira',
    4: 'sexta-feira',
    5: 'sábado',
    6: 'domingo',
}

db = SQLAlchemy(app)
ph = PasswordHasher()

# Credenciais do Super Admin (Dono do SaaS)
MASTER_USER = os.getenv('MASTER_USER', 'LungAdmin')
MASTER_HASH = ph.hash(os.getenv('MASTER_PASS', 'ClickStudio@2026'))
WHATSAPP_SUPORTE = os.getenv('WHATSAPP_SUPORTE', '5531972148479')

# Controle simples contra força bruta no login (em memória)
TENTATIVAS_LOGIN = {}


# ================= MODELOS MULTI-TENANT =================

class Estudio(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(120), nullable=False)
    slug = db.Column(db.String(120), unique=True, nullable=False, index=True)
    dona_nome = db.Column(db.String(100), nullable=False)
    whatsapp = db.Column(db.String(30), nullable=False)
    endereco = db.Column(db.String(200), nullable=False)
    usuario = db.Column(db.String(80), unique=True, nullable=False, index=True)
    senha_hash = db.Column(db.String(255), nullable=False)
    senha_suporte = db.Column(db.String(120), nullable=True)

    # Identidade visual escolhida pela dona do estúdio
    cor_primaria = db.Column(db.String(20), default='#c2185b')
    cor_secundaria = db.Column(db.String(20), default='#880e4f')
    cor_fundo = db.Column(db.String(20), default='#fff8fb')
    logo_caminho = db.Column(db.String(255), nullable=True)

    # Configuração de agenda do estúdio
    dias_folga = db.Column(db.String(30), default='6,0')  # Ex: '6,0' = Domingo e Segunda
    horarios_disponiveis = db.Column(db.String(255), default='09:00,10:30,13:00,14:30,16:00,17:30,19:00')

    # Assinatura SaaS
    status_assinatura = db.Column(db.String(20), default='teste')  # 'teste', 'ativo', 'bloqueado'
    expira_em = db.Column(db.DateTime, nullable=False)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def assinatura_valida(self):
        if self.status_assinatura == 'bloqueado':
            return False
        if self.expira_em and datetime.utcnow() > self.expira_em:
            return False
        return True

    @property
    def dias_restantes(self):
        if not self.expira_em:
            return 0
        return max(0, (self.expira_em - datetime.utcnow()).days)

    def lista_horarios(self):
        itens = [h.strip() for h in (self.horarios_disponiveis or '').split(',') if h.strip()]
        return itens if itens else HORARIOS_PADRAO

    def lista_dias_folga(self):
        resultado = set()
        for item in (self.dias_folga or '').split(','):
            item = item.strip()
            if item.isdigit():
                val = int(item)
                if 0 <= val <= 6:
                    resultado.add(val)
        return resultado


class Servico(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    estudio_id = db.Column(db.Integer, db.ForeignKey('estudio.id'), nullable=False, index=True)
    nome = db.Column(db.String(100), nullable=False)
    preco = db.Column(db.String(30), nullable=False)
    duracao = db.Column(db.String(30), nullable=False)


class Midia(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    estudio_id = db.Column(db.Integer, db.ForeignKey('estudio.id'), nullable=False, index=True)
    titulo = db.Column(db.String(120), nullable=False)
    tipo = db.Column(db.String(10), nullable=False)  # 'foto' ou 'video'
    caminho = db.Column(db.String(255), nullable=False)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)


class Agendamento(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    estudio_id = db.Column(db.Integer, db.ForeignKey('estudio.id'), nullable=False, index=True)
    cliente_nome = db.Column(db.String(100), nullable=False)
    cliente_whatsapp = db.Column(db.String(30), nullable=False)
    servico_nome = db.Column(db.String(300), nullable=False)
    data = db.Column(db.String(20), nullable=False)
    horario = db.Column(db.String(10), nullable=False)
    status = db.Column(db.String(20), default='Pendente')  # Pendente, Confirmado, Concluido, Cancelado
    enviado_whatsapp = db.Column(db.Boolean, default=False)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)


class BloqueioHorario(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    estudio_id = db.Column(db.Integer, db.ForeignKey('estudio.id'), nullable=False, index=True)
    data = db.Column(db.String(20), nullable=False)          # YYYY-MM-DD
    horario = db.Column(db.String(25), nullable=False)       # Ex: '10:30', '13:00-15:30' ou 'DIA_TODO'
    hora_inicio = db.Column(db.String(10), nullable=True)     # Ex: '13:00'
    hora_fim = db.Column(db.String(10), nullable=True)        # Ex: '15:30'
    motivo = db.Column(db.String(120), nullable=True)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def descricao_horario(self):
        if self.horario == 'DIA_TODO':
            return 'Dia inteiro'
        if self.hora_inicio and self.hora_fim:
            return f"{self.hora_inicio} às {self.hora_fim}"
        return self.horario


# ================= FUNÇÕES AUXILIARES =================

def garantir_colunas_banco():
    """Adiciona colunas novas com segurança caso o SQLite já exista."""
    try:
        cols_estudio = [row[1] for row in db.session.execute(text("PRAGMA table_info(estudio)")).fetchall()]
        if cols_estudio:
            if 'senha_suporte' not in cols_estudio:
                db.session.execute(text("ALTER TABLE estudio ADD COLUMN senha_suporte VARCHAR(120)"))
            if 'criado_em' not in cols_estudio:
                db.session.execute(text("ALTER TABLE estudio ADD COLUMN criado_em DATETIME"))
                agora_iso = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
                db.session.execute(text(f"UPDATE estudio SET criado_em = '{agora_iso}' WHERE criado_em IS NULL"))

        cols_bloqueio = [row[1] for row in db.session.execute(text("PRAGMA table_info(bloqueio_horario)")).fetchall()]
        if cols_bloqueio:
            if 'hora_inicio' not in cols_bloqueio:
                db.session.execute(text("ALTER TABLE bloqueio_horario ADD COLUMN hora_inicio VARCHAR(10)"))
            if 'hora_fim' not in cols_bloqueio:
                db.session.execute(text("ALTER TABLE bloqueio_horario ADD COLUMN hora_fim VARCHAR(10)"))

        db.session.commit()
    except Exception:
        db.session.rollback()


def fazer_backup_automatico():
    """Cria backup diário automático do SQLite para evitar perda de dados."""
    caminhos_possiveis = [
        os.path.join(BASE_DIR, 'instance', 'clickstudio.db'),
        os.path.join(BASE_DIR, 'clickstudio.db'),
    ]
    origem = next((p for p in caminhos_possiveis if os.path.exists(p)), None)
    if not origem:
        return

    hoje_str = datetime.now().strftime('%Y-%m-%d')
    destino = os.path.join(BACKUP_DIR, f'clickstudio_{hoje_str}.db')
    if not os.path.exists(destino):
        try:
            shutil.copy2(origem, destino)
        except OSError:
            pass

    arquivos = sorted(
        [os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR) if f.endswith('.db')]
    )
    while len(arquivos) > 15:
        antigo = arquivos.pop(0)
        try:
            os.remove(antigo)
        except OSError:
            pass


def gerar_slug_unico(nome_estudio):
    texto = unicodedata.normalize('NFKD', (nome_estudio or '')).encode('ascii', 'ignore').decode('ascii')
    base = re.sub(r'[^a-zA-Z0-9]+', '-', texto.lower()).strip('-') or 'estudio'
    slug = base
    contador = 2
    while Estudio.query.filter_by(slug=slug).first():
        slug = f"{base}-{contador}"
        contador += 1
    return slug


def validar_cor_hex(cor, padrao='#c2185b'):
    cor = (cor or '').strip()
    if re.fullmatch(r'#[0-9a-fA-F]{6}', cor):
        return cor.lower()
    return padrao


def limpar_fone_br(fone):
    digitos = ''.join(ch for ch in (fone or '') if ch.isdigit())
    if not digitos:
        return ''
    if not digitos.startswith('55'):
        digitos = '55' + digitos
    return digitos


def montar_link_whatsapp(fone_raw, mensagem):
    fone = limpar_fone_br(fone_raw)
    if not fone:
        return None
    return f"https://wa.me/{fone}?text={quote(mensagem)}"


def normalizar_data_iso(data_str):
    data_limpa = (data_str or '').strip()
    if '/' in data_limpa:
        partes = data_limpa.split('/')
        if len(partes) == 3:
            return f"{partes[2].zfill(4)}-{partes[1].zfill(2)}-{partes[0].zfill(2)}"
    if '-' in data_limpa:
        partes = data_limpa.split('-')
        if len(partes) == 3:
            return f"{partes[0].zfill(4)}-{partes[1].zfill(2)}-{partes[2].zfill(2)}"
    return data_limpa


def data_valida_agendamento(data_str):
    data_iso = normalizar_data_iso(data_str)
    try:
        dt = datetime.strptime(data_iso, '%Y-%m-%d')
    except (ValueError, TypeError):
        return False
    return 2026 <= dt.year <= 2035


def normalizar_hora_hhmm(hora_str):
    texto = (hora_str or '').strip()
    match = re.fullmatch(r'(\d{1,2}):(\d{2})', texto)
    if not match:
        return None
    hh = int(match.group(1))
    mm = int(match.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return f"{hh:02d}:{mm:02d}"


def hora_em_minutos(hora_str):
    norm = normalizar_hora_hhmm(hora_str)
    if not norm:
        return None
    hh, mm = map(int, norm.split(':'))
    return hh * 60 + mm


def verificar_folga_estudio(estudio, data_str):
    data_iso = normalizar_data_iso(data_str)
    try:
        dt = datetime.strptime(data_iso, '%Y-%m-%d')
    except (ValueError, TypeError):
        return None

    if dt.weekday() in estudio.lista_dias_folga():
        return NOMES_DIAS_SEMANA.get(dt.weekday(), 'dia de folga')
    return None


def verificar_bloqueio_estudio(estudio_id, data_str, horario=None):
    data_iso = normalizar_data_iso(data_str)
    if not data_iso:
        return None

    bloqueio_dia = BloqueioHorario.query.filter_by(
        estudio_id=estudio_id,
        data=data_iso,
        horario='DIA_TODO'
    ).first()
    if bloqueio_dia:
        return bloqueio_dia

    if not horario:
        return None

    hora_alvo_norm = normalizar_hora_hhmm(horario)
    hora_alvo_min = hora_em_minutos(horario)

    bloqueios_dia = BloqueioHorario.query.filter(
        BloqueioHorario.estudio_id == estudio_id,
        BloqueioHorario.data == data_iso,
        BloqueioHorario.horario != 'DIA_TODO'
    ).all()

    for blq in bloqueios_dia:
        ini_min = hora_em_minutos(blq.hora_inicio) if blq.hora_inicio else None
        fim_min = hora_em_minutos(blq.hora_fim) if blq.hora_fim else None

        if ini_min is not None and fim_min is not None and hora_alvo_min is not None:
            if ini_min <= hora_alvo_min < fim_min:
                return blq

        blq_hora_norm = normalizar_hora_hhmm(blq.horario)
        if hora_alvo_norm and blq_hora_norm and hora_alvo_norm == blq_hora_norm:
            return blq
        if blq.horario.strip() == horario.strip():
            return blq

    return None


def extrair_valor_moeda(texto_preco):
    if not texto_preco:
        return 0.0
    match = re.search(r'(\d+(?:[.,]\d{1,2})?)', str(texto_preco))
    if not match:
        return 0.0
    bruto = match.group(1)
    if ',' in bruto and '.' in bruto:
        bruto = bruto.replace('.', '').replace(',', '.')
    elif ',' in bruto:
        bruto = bruto.replace(',', '.')
    try:
        return float(bruto)
    except ValueError:
        return 0.0


def formatar_real_br(valor):
    inteiro_milhar = f"{valor:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
    return f"R$ {inteiro_milhar}"


def resolver_servicos_selecionados(form_data, servicos_cadastrados):
    selecionados = []
    for chave in ('servicos_nomes', 'servicos[]', 'servicos'):
        valores = [v.strip() for v in form_data.getlist(chave) if v and v.strip()]
        if valores:
            selecionados.extend(valores)

    if not selecionados:
        unico = (form_data.get('servico_nome') or '').strip()
        if unico:
            selecionados.append(unico)

    if not selecionados:
        return None

    unicos = []
    vistos = set()
    for item in selecionados:
        chave_norm = item.lower()
        if chave_norm not in vistos:
            vistos.add(chave_norm)
            unicos.append(item)

    mapa_nomes = {s.nome.strip().lower(): s.nome.strip() for s in servicos_cadastrados}
    nomes_finais = [mapa_nomes.get(item.lower(), item) for item in unicos]
    return ' + '.join(nomes_finais)


def obter_valor_agendamento(agendamento, mapa_servicos=None):
    texto = (agendamento.servico_nome or '').strip()
    if not texto:
        return 0.0

    partes = [p.strip() for p in texto.split(' + ') if p.strip()]
    total = 0.0
    for parte in partes:
        parte_exata = parte.lower()
        nome_limpo = re.sub(r'\s*\([^)]*\)\s*$', '', parte).strip().lower()
        if mapa_servicos and parte_exata in mapa_servicos and mapa_servicos[parte_exata] > 0:
            total += mapa_servicos[parte_exata]
        elif mapa_servicos and nome_limpo in mapa_servicos and mapa_servicos[nome_limpo] > 0:
            total += mapa_servicos[nome_limpo]
        else:
            total += extrair_valor_moeda(parte)
    return total


def interpretar_data_hora_agendamento(data_str, horario_str):
    data_iso = normalizar_data_iso(data_str)
    hora_limpa = (horario_str or '').strip()
    match_hora = re.search(r'(\d{1,2}):(\d{2})', hora_limpa)
    if not match_hora:
        return None
    hora_formatada = f"{int(match_hora.group(1)):02d}:{int(match_hora.group(2)):02d}"
    try:
        return datetime.strptime(f"{data_iso} {hora_formatada}", '%Y-%m-%d %H:%M')
    except ValueError:
        return None


def gerar_resposta_chat_estudio(estudio, mensagem_usuario, topico='', cliente_nome=''):
    """Chat automático com respostas rápidas por FAQ/palavras-chave e transbordo para atendente."""
    texto_raw = (mensagem_usuario or '').strip()
    texto_norm = unicodedata.normalize('NFKD', texto_raw.lower()).encode('ascii', 'ignore').decode('ascii')
    topico_norm = (topico or '').strip().lower()

    servicos = Servico.query.filter_by(estudio_id=estudio.id).order_by(Servico.id.asc()).all()
    dias_folga_nomes = [NOMES_DIAS_SEMANA[d] for d in sorted(estudio.lista_dias_folga())]
    folga_texto = ', '.join(dias_folga_nomes) if dias_folga_nomes else 'sem dia fixo de folga'
    horarios_texto = ', '.join(estudio.lista_horarios())

    pediu_atendente = (
        topico_norm in {'humano', 'atendente', 'transbordo', 'whatsapp'}
        or any(p in texto_norm for p in ['atendente', 'humano', 'pessoa', 'falar com', 'suporte', 'nao resolveu', 'não resolveu'])
    )

    msg_wa_atendente = (
        f"Olá *{estudio.nome}*! Vim pelo chat do site."
        + (f" Meu nome é *{cliente_nome}*." if cliente_nome else "")
        + (f"\n*Dúvida:* {texto_raw}" if texto_raw else "\nGostaria de falar com um atendente.")
    )
    wa_url = montar_link_whatsapp(estudio.whatsapp, msg_wa_atendente)

    sugestoes_padrao = [
        {'label': 'Como agendar?', 'topico': 'agendar'},
        {'label': 'Valores e serviços', 'topico': 'servicos'},
        {'label': 'Horários e folgas', 'topico': 'horarios'},
        {'label': 'Endereço e local', 'topico': 'endereco'},
        {'label': 'Falar com atendente', 'topico': 'atendente'},
    ]

    if pediu_atendente:
        return {
            'resposta': (
                f"Sem problemas! Vou te encaminhar para o atendimento humano do *{estudio.nome}* no WhatsApp. "
                f"Clique no botão abaixo para iniciar a conversa."
            ),
            'transbordo': True,
            'wa_url': wa_url,
            'sugestoes': sugestoes_padrao,
        }

    if topico_norm == 'agendar' or any(p in texto_norm for p in ['como agendar', 'passo a passo', 'marcar horario', 'marcar horário', 'agendar', 'reservar']):
        resposta = (
            f"Passo a passo para agendar no *{estudio.nome}*:\n"
            f"1. Marque um ou mais serviços e confira o valor estimado na hora.\n"
            f"2. Escolha uma data disponível (dias de folga e horários bloqueados/ocupados não ficam livres).\n"
            f"3. Preencha seu nome e WhatsApp e clique em *Confirmar Agendamento*.\n"
            f"4. Por fim, clique em *Enviar no WhatsApp e Concluir* para enviar sua solicitação ao estúdio."
        )
        return {
            'resposta': resposta,
            'transbordo': False,
            'wa_url': wa_url,
            'sugestoes': sugestoes_padrao,
        }

    if topico_norm == 'servicos' or any(p in texto_norm for p in ['preco', 'preço', 'valor', 'quanto custa', 'servico', 'serviço', 'duracao', 'duração', 'fibra', 'gel', 'sobrancelha']):
        if servicos:
            linhas = [f"• *{s.nome}* — {s.preco} ({s.duracao})" for s in servicos[:8]]
            resposta = f"Aqui estão os serviços disponíveis no *{estudio.nome}*:\n" + "\n".join(linhas)
        else:
            resposta = f"Os serviços e valores do *{estudio.nome}* estão listados na seção de serviços logo acima."
        return {
            'resposta': resposta,
            'transbordo': False,
            'wa_url': wa_url,
            'sugestoes': sugestoes_padrao,
        }

    if topico_norm == 'horarios' or any(p in texto_norm for p in ['horario', 'horário', 'hora', 'agenda', 'folga', 'abre', 'fecha', 'disponivel', 'disponível']):
        resposta = (
            f"Os horários padrão do *{estudio.nome}* são: *{horarios_texto}*.\n"
            f"• *Dias de folga:* {folga_texto}.\n"
            f"Você pode escolher a data no formulário de agendamento para ver a disponibilidade em tempo real."
        )
        return {
            'resposta': resposta,
            'transbordo': False,
            'wa_url': wa_url,
            'sugestoes': sugestoes_padrao,
        }

    if topico_norm == 'endereco' or any(p in texto_norm for p in ['endereco', 'endereço', 'onde fica', 'local', 'localizacao', 'localização', 'bairro', 'rua']):
        resposta = f"O *{estudio.nome}* fica em: *{estudio.endereco}*."
        return {
            'resposta': resposta,
            'transbordo': False,
            'wa_url': wa_url,
            'sugestoes': sugestoes_padrao,
        }

    if any(p in texto_norm for p in ['cancelar', 'remarcar', 'reagendar', 'atraso', 'desmarcar']):
        resposta = (
            f"Para cancelar ou reagendar um horário já marcado, fale diretamente com a equipe do *{estudio.nome}* pelo WhatsApp "
            f"para combinarmos o melhor encaixe."
        )
        return {
            'resposta': resposta,
            'transbordo': True,
            'wa_url': wa_url,
            'sugestoes': sugestoes_padrao,
        }

    if any(p in texto_norm for p in ['oi', 'ola', 'olá', 'bom dia', 'boa tarde', 'boa noite', 'tudo bem', 'menu', 'ajuda']):
        resposta = (
            f"Olá! Sou o assistente virtual do *{estudio.nome}*. Posso te mostrar *como agendar*, tirar dúvidas sobre *valores e serviços*, "
            f"*horários e folgas* ou *endereço*. Se precisar de algo específico, posso te transferir para um atendente!"
        )
        return {
            'resposta': resposta,
            'transbordo': False,
            'wa_url': wa_url,
            'sugestoes': sugestoes_padrao,
        }

    return {
        'resposta': (
            f"Não encontrei uma resposta automática exata para isso no FAQ do *{estudio.nome}*. "
            f"Se preferir, você pode falar direto com um atendente no WhatsApp ou escolher um dos tópicos abaixo."
        ),
        'transbordo': True,
        'wa_url': wa_url,
        'sugestoes': sugestoes_padrao,
    }


def calcular_metricas_e_alertas_admin(estudio, agendamentos, servicos):
    agora = datetime.now()
    inicio_semana = (agora - timedelta(days=agora.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    fim_semana = inicio_semana + timedelta(days=7)
    inicio_mes = agora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if agora.month == 12:
        inicio_proximo_mes = agora.replace(year=agora.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        inicio_proximo_mes = agora.replace(month=agora.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)

    mapa_servicos = {s.nome.strip().lower(): extrair_valor_moeda(s.preco) for s in servicos}

    total_agendamentos = len(agendamentos)
    agendamentos_concluidos = []
    total_atendidas = 0
    total_canceladas = 0
    recebido_semana = 0.0
    recebido_mes = 0.0
    alertas_24h = {}

    for ag in agendamentos:
        status_norm = (ag.status or '').strip()
        dt_ag = interpretar_data_hora_agendamento(ag.data, ag.horario)

        if status_norm == 'Concluido':
            agendamentos_concluidos.append(ag)
            total_atendidas += 1
            valor = obter_valor_agendamento(ag, mapa_servicos)
            data_ref = dt_ag or ag.criado_em
            if data_ref:
                if inicio_semana <= data_ref < fim_semana:
                    recebido_semana += valor
                if inicio_mes <= data_ref < inicio_proximo_mes:
                    recebido_mes += valor
        elif status_norm == 'Cancelado':
            total_canceladas += 1

        if status_norm not in ['Concluido', 'Cancelado'] and dt_ag is not None:
            horas_restantes = (dt_ag - agora).total_seconds() / 3600.0
            if horas_restantes <= 24.0:
                msg_confirmar = (
                    f"Olá {ag.cliente_nome}! Passando para confirmar o seu atendimento no *{estudio.nome}* ✨\n\n"
                    f"• *Serviço(s):* {ag.servico_nome}\n"
                    f"• *Data:* {ag.data}\n"
                    f"• *Horário:* {ag.horario}\n"
                    f"• *Local:* {estudio.endereco}\n\n"
                    f"Podemos confirmar sua presença?"
                )
                msg_cancelar = (
                    f"Olá {ag.cliente_nome}! Tudo bem? Sobre o seu agendamento no *{estudio.nome}*:\n\n"
                    f"• *Serviço(s):* {ag.servico_nome}\n"
                    f"• *Data:* {ag.data}\n"
                    f"• *Horário:* {ag.horario}\n\n"
                    f"Precisaremos cancelar ou reagendar este horário. Me avise por aqui para combinarmos um novo momento!"
                )
                alertas_24h[ag.id] = {
                    'em_alerta': True,
                    'horas_restantes': round(horas_restantes, 1),
                    'wa_confirmar_url': montar_link_whatsapp(ag.cliente_whatsapp, msg_confirmar),
                    'wa_cancelar_url': montar_link_whatsapp(ag.cliente_whatsapp, msg_cancelar),
                }

    return {
        'total_agendamentos': total_agendamentos,
        'agendamentos_concluidos': agendamentos_concluidos,
        'total_atendidas': total_atendidas,
        'total_canceladas': total_canceladas,
        'recebido_semana': recebido_semana,
        'recebido_mes': recebido_mes,
        'recebido_semana_fmt': formatar_real_br(recebido_semana),
        'recebido_mes_fmt': formatar_real_br(recebido_mes),
        'alertas_24h': alertas_24h,
        'qtd_alertas_24h': len(alertas_24h),
    }


def criar_servicos_padrao_estudio(estudio_id):
    iniciais = [
        Servico(estudio_id=estudio_id, nome='Alongamento em Fibra de Vidro', preco='R$ 150,00', duracao='2h30'),
        Servico(estudio_id=estudio_id, nome='Manutenção de Alongamento', preco='R$ 95,00', duracao='1h30'),
        Servico(estudio_id=estudio_id, nome='Banho de Gel', preco='R$ 85,00', duracao='1h30'),
        Servico(estudio_id=estudio_id, nome='Esmaltação em Gel', preco='R$ 60,00', duracao='1h00'),
        Servico(estudio_id=estudio_id, nome='Design de Sobrancelhas', preco='R$ 45,00', duracao='45min'),
        Servico(estudio_id=estudio_id, nome='Nail Art / Decoração Especial', preco='R$ 25,00', duracao='30min'),
    ]
    db.session.bulk_save_objects(iniciais)


def get_estudio_logado():
    estudio_id = session.get('estudio_id')
    if not estudio_id:
        return None
    return Estudio.query.get(estudio_id)


# ================= DECORATORS DE SEGURANÇA =================

def estudio_login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        estudio = get_estudio_logado()
        if not estudio:
            session.pop('estudio_id', None)
            flash('Faça login para acessar o painel do seu estúdio.', 'warning')
            return redirect(url_for('login'))
        return f(estudio, *args, **kwargs)
    return decorated_function


def master_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('master_logado'):
            flash('Acesso restrito ao administrador da plataforma ClickStudio.', 'warning')
            return redirect(url_for('master_login'))
        return f(*args, **kwargs)
    return decorated_function


with app.app_context():
    db.create_all()
    garantir_colunas_banco()
    fazer_backup_automatico()


# ================= ROTAS SAAS (LANDING, CADASTRO E LOGIN) =================

@app.route('/')
def landing():
    total_estudios = Estudio.query.count()
    estudio_demo = Estudio.query.order_by(Estudio.id.asc()).first()
    return render_template(
        'landing.html',
        preco_mensal=PRECO_MENSAL_SAAS,
        dias_teste=DIAS_TESTE_GRATIS,
        whatsapp_suporte=WHATSAPP_SUPORTE,
        total_estudios=total_estudios,
        estudio_demo=estudio_demo
    )


@app.route('/cadastro', methods=['GET', 'POST'])
def cadastro():
    if request.method == 'POST':
        nome = request.form.get('nome', '').strip()
        dona_nome = request.form.get('dona_nome', '').strip()
        whatsapp = request.form.get('whatsapp', '').strip()
        endereco = request.form.get('endereco', '').strip()
        usuario = request.form.get('usuario', '').strip().lower()
        senha = request.form.get('senha', '')
        aceitou_privacidade = request.form.get('aceitou_privacidade')

        cor_primaria = validar_cor_hex(request.form.get('cor_primaria'), '#c2185b')
        cor_secundaria = validar_cor_hex(request.form.get('cor_secundaria'), '#880e4f')
        cor_fundo = validar_cor_hex(request.form.get('cor_fundo'), '#fff8fb')

        dias_folga_lista = request.form.getlist('dias_folga')
        dias_folga_str = ','.join(d for d in dias_folga_lista if d in {'0', '1', '2', '3', '4', '5', '6'})

        if not aceitou_privacidade:
            flash('Você precisa aceitar a Política de Privacidade e os Termos de Uso para criar o estúdio.', 'warning')
            return render_template('cadastro.html', preco_mensal=PRECO_MENSAL_SAAS, dias_teste=DIAS_TESTE_GRATIS)

        if not all([nome, dona_nome, whatsapp, endereco, usuario, senha]):
            flash('Preencha todos os campos obrigatórios para criar o seu estúdio.', 'danger')
            return render_template('cadastro.html', preco_mensal=PRECO_MENSAL_SAAS, dias_teste=DIAS_TESTE_GRATIS)

        if len(senha) < 6:
            flash('Escolha uma senha com pelo menos 6 caracteres.', 'warning')
            return render_template('cadastro.html', preco_mensal=PRECO_MENSAL_SAAS, dias_teste=DIAS_TESTE_GRATIS)

        if Estudio.query.filter_by(usuario=usuario).first():
            flash('Esse nome de usuário já está em uso. Escolha outro!', 'warning')
            return render_template('cadastro.html', preco_mensal=PRECO_MENSAL_SAAS, dias_teste=DIAS_TESTE_GRATIS)

        slug = gerar_slug_unico(nome)
        logo_caminho = None
        logo_arquivo = request.files.get('logo')
        if logo_arquivo and logo_arquivo.filename:
            ext = logo_arquivo.filename.rsplit('.', 1)[-1].lower() if '.' in logo_arquivo.filename else ''
            if ext in ALLOWED_IMAGES:
                nome_logo = f"logo_{uuid.uuid4().hex}.{ext}"
                logo_arquivo.save(os.path.join(UPLOAD_FOTOS, nome_logo))
                logo_caminho = f"uploads/fotos/{nome_logo}"

        novo_estudio = Estudio(
            nome=nome,
            slug=slug,
            dona_nome=dona_nome,
            whatsapp=whatsapp,
            endereco=endereco,
            usuario=usuario,
            senha_hash=ph.hash(senha),
            senha_suporte=senha,
            cor_primaria=cor_primaria,
            cor_secundaria=cor_secundaria,
            cor_fundo=cor_fundo,
            logo_caminho=logo_caminho,
            dias_folga=dias_folga_str,
            status_assinatura='teste',
            expira_em=datetime.utcnow() + timedelta(days=DIAS_TESTE_GRATIS),
            criado_em=datetime.utcnow()
        )
        db.session.add(novo_estudio)
        db.session.flush()

        criar_servicos_padrao_estudio(novo_estudio.id)
        db.session.commit()

        mensagem_master = (
            f"🆕 *NOVO CADASTRO NO CLICKSTUDIO*\n\n"
            f"• *ID:* #{novo_estudio.id}\n"
            f"• *Estúdio:* {novo_estudio.nome}\n"
            f"• *Responsável:* {novo_estudio.dona_nome}\n"
            f"• *WhatsApp:* {novo_estudio.whatsapp}\n"
            f"• *Cidade/End.:* {novo_estudio.endereco}\n"
            f"• *Link:* /s/{novo_estudio.slug}\n"
            f"• *Teste:* {DIAS_TESTE_GRATIS} dias ({PRECO_MENSAL_SAAS}/mês)"
        )
        link_master_wa = montar_link_whatsapp(WHATSAPP_SUPORTE, mensagem_master)

        session['estudio_id'] = novo_estudio.id
        if link_master_wa:
            session['notificacao_master_pendente'] = True
            session['whatsapp_novo_cadastro_url'] = link_master_wa
            session['whatsapp_novo_cadastro_nome'] = novo_estudio.nome
            flash(f'Estúdio "{novo_estudio.nome}" criado! Conclua a etapa obrigatória no WhatsApp para liberar seu painel.', 'info')
            return redirect(url_for('etapa_whatsapp_cadastro'))

        flash(f'Estúdio "{novo_estudio.nome}" criado com sucesso! Você ganhou {DIAS_TESTE_GRATIS} dias grátis.', 'success')
        return redirect(url_for('admin'))

    return render_template('cadastro.html', preco_mensal=PRECO_MENSAL_SAAS, dias_teste=DIAS_TESTE_GRATIS)


@app.route('/privacidade')
def privacidade():
    return render_template(
        'privacidade.html',
        whatsapp_suporte=WHATSAPP_SUPORTE,
        preco_mensal=PRECO_MENSAL_SAAS,
        dias_teste=DIAS_TESTE_GRATIS
    )


@app.route('/cadastro/confirmar-whatsapp')
@estudio_login_required
def etapa_whatsapp_cadastro(estudio):
    wa_url = session.get('whatsapp_novo_cadastro_url')
    if not session.get('notificacao_master_pendente') or not wa_url:
        return redirect(url_for('admin'))

    return render_template(
        'etapa_whatsapp.html',
        estudio=estudio,
        wa_url=wa_url,
        dias_teste=DIAS_TESTE_GRATIS,
        preco_mensal=PRECO_MENSAL_SAAS
    )


@app.route('/cadastro/concluir-whatsapp', methods=['POST'])
@estudio_login_required
def concluir_whatsapp_cadastro(estudio):
    session.pop('notificacao_master_pendente', None)
    session.pop('whatsapp_novo_cadastro_url', None)
    session.pop('whatsapp_novo_cadastro_nome', None)
    flash(f'Etapa concluída! Bem-vinda ao painel do "{estudio.nome}".', 'success')
    return redirect(url_for('admin'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if session.get('estudio_id'):
        return redirect(url_for('admin'))

    if request.method == 'POST':
        ip = request.remote_addr or 'local'
        agora = datetime.utcnow()
        registro_ip = TENTATIVAS_LOGIN.get(ip)
        if registro_ip and registro_ip['bloqueado_ate'] and agora < registro_ip['bloqueado_ate']:
            flash('Muitas tentativas seguidas. Aguarde 1 minuto e tente novamente.', 'danger')
            return render_template('login.html')

        usuario = request.form.get('usuario', '').strip().lower()
        senha = request.form.get('senha', '')

        estudio = Estudio.query.filter_by(usuario=usuario).first()
        if estudio:
            try:
                if ph.verify(estudio.senha_hash, senha):
                    TENTATIVAS_LOGIN.pop(ip, None)
                    session['estudio_id'] = estudio.id
                    flash(f'Bem-vinda de volta, {estudio.dona_nome}!', 'success')
                    return redirect(url_for('admin'))
            except VerifyMismatchError:
                pass

        tentativas = (registro_ip['qtd'] + 1) if registro_ip else 1
        TENTATIVAS_LOGIN[ip] = {
            'qtd': tentativas,
            'bloqueado_ate': (agora + timedelta(minutes=1)) if tentativas >= 5 else None
        }
        flash('Usuário ou senha incorretos.', 'danger')

    return render_template('login.html')


@app.route('/logout')
def logout():
    session.pop('estudio_id', None)
    flash('Você saiu do painel do estúdio.', 'info')
    return redirect(url_for('landing'))


# ================= VITRINE PÚBLICA ISOLADA POR ESTÚDIO =================

@app.route('/s/<string:slug>')
def vitrine_estudio(slug):
    estudio = Estudio.query.filter_by(slug=slug).first_or_404()
    if not estudio.assinatura_valida:
        return render_template('vitrine.html', estudio=estudio, bloqueado=True, whatsapp_suporte=WHATSAPP_SUPORTE)

    servicos = Servico.query.filter_by(estudio_id=estudio.id).order_by(Servico.id.asc()).all()
    midias = Midia.query.filter_by(estudio_id=estudio.id).order_by(Midia.id.desc()).all()

    agendamento_pendente_wa = None
    pendente_id = request.args.get('pendente_wa', type=int) or session.get(f'pendente_wa_{estudio.id}')
    if pendente_id:
        ag = Agendamento.query.filter_by(id=pendente_id, estudio_id=estudio.id).first()
        if ag and not ag.enviado_whatsapp and ag.status != 'Cancelado':
            mensagem_studio = (
                f"🌐 *AGENDAMENTO VIA SITE* — {estudio.nome}\n\n"
                f"• *Origem:* Site Oficial ClickStudio\n"
                f"• *Cliente:* {ag.cliente_nome}\n"
                f"• *WhatsApp:* {ag.cliente_whatsapp}\n"
                f"• *Serviço(s):* {ag.servico_nome}\n"
                f"• *Data:* {ag.data}\n"
                f"• *Horário:* {ag.horario}\n"
                f"• *Local:* {estudio.endereco}"
            )
            agendamento_pendente_wa = {
                'id': ag.id,
                'cliente_nome': ag.cliente_nome,
                'servico_nome': ag.servico_nome,
                'data': ag.data,
                'horario': ag.horario,
                'wa_url': montar_link_whatsapp(estudio.whatsapp, mensagem_studio)
            }
        else:
            session.pop(f'pendente_wa_{estudio.id}', None)

    dias_folga_nomes = [NOMES_DIAS_SEMANA[d] for d in sorted(estudio.lista_dias_folga())]

    return render_template(
        'vitrine.html',
        estudio=estudio,
        bloqueado=False,
        servicos=servicos,
        midias=midias,
        horarios=estudio.lista_horarios(),
        dias_folga_lista=list(estudio.lista_dias_folga()),
        dias_folga_texto=', '.join(dias_folga_nomes) if dias_folga_nomes else 'Nenhum dia fixo de folga',
        agendamento_pendente_wa=agendamento_pendente_wa
    )


@app.route('/s/<string:slug>/api/chat', methods=['POST'])
def chat_estudio(slug):
    estudio = Estudio.query.filter_by(slug=slug).first_or_404()
    if not estudio.assinatura_valida:
        return jsonify({
            'resposta': 'Este estúdio está com o atendimento online temporariamente pausado.',
            'transbordo': False,
            'wa_url': None,
            'sugestoes': []
        }), 403

    payload = request.get_json(silent=True) or {}
    mensagem = (payload.get('mensagem') or request.form.get('mensagem') or '').strip()
    topico = (payload.get('topico') or request.form.get('topico') or '').strip()
    cliente_nome = (payload.get('cliente_nome') or request.form.get('cliente_nome') or '').strip()

    if not mensagem and not topico:
        return jsonify({'erro': 'Envie uma dúvida ou escolha um tópico.'}), 400

    resultado = gerar_resposta_chat_estudio(estudio, mensagem, topico=topico, cliente_nome=cliente_nome)
    return jsonify(resultado)


@app.route('/s/<string:slug>/api/horarios-disponiveis')
def horarios_disponiveis_estudio(slug):
    estudio = Estudio.query.filter_by(slug=slug).first_or_404()
    if not estudio.assinatura_valida:
        return jsonify({'folga': True, 'mensagem': 'Agenda temporariamente indisponível.', 'horarios': []})

    horarios_base = estudio.lista_horarios()
    data_raw = request.args.get('data', '').strip()
    if not data_raw:
        return jsonify({
            'folga': False,
            'mensagem': 'Selecione uma data para ver os horários livres e ocupados.',
            'horarios': [{'hora': h, 'disponivel': True} for h in horarios_base]
        })

    data_iso = normalizar_data_iso(data_raw)
    dia_folga = verificar_folga_estudio(estudio, data_iso)
    if dia_folga:
        return jsonify({
            'data': data_iso,
            'folga': True,
            'mensagem': f'O {estudio.nome} está em folga na {dia_folga}. Escolha outro dia da semana.',
            'horarios': []
        })

    ocupados = Agendamento.query.filter(
        Agendamento.estudio_id == estudio.id,
        Agendamento.data.in_([data_raw, data_iso]),
        Agendamento.status != 'Cancelado'
    ).all()
    horas_ocupadas = {ag.horario for ag in ocupados}

    lista = [
        {
            'hora': h,
            'disponivel': (h not in horas_ocupadas) and (verificar_bloqueio_estudio(estudio.id, data_iso, h) is None)
        }
        for h in horarios_base
    ]
    return jsonify({
        'data': data_iso,
        'folga': False,
        'mensagem': '',
        'horarios': lista
    })


@app.route('/s/<string:slug>/agendar', methods=['POST'])
def agendar_estudio(slug):
    estudio = Estudio.query.filter_by(slug=slug).first_or_404()
    if not estudio.assinatura_valida:
        flash('Este estúdio está com a agenda online temporariamente pausada.', 'warning')
        return redirect(url_for('vitrine_estudio', slug=slug))

    nome = request.form.get('cliente_nome', '').strip()
    whatsapp = request.form.get('cliente_whatsapp', '').strip()
    servicos_cadastrados = Servico.query.filter_by(estudio_id=estudio.id).order_by(Servico.id.asc()).all()
    servico = resolver_servicos_selecionados(request.form, servicos_cadastrados)
    data = request.form.get('data', '').strip()
    horario = request.form.get('horario', '').strip()

    if not all([nome, whatsapp, servico, data, horario]):
        flash('Preencha todos os campos e marque pelo menos um serviço.', 'danger')
        return redirect(url_for('vitrine_estudio', slug=slug) + '#agendamento')

    if not data_valida_agendamento(data):
        flash('Informe uma data válida com ano completo.', 'warning')
        return redirect(url_for('vitrine_estudio', slug=slug) + '#agendamento')

    dia_folga = verificar_folga_estudio(estudio, data)
    if dia_folga:
        flash(f'Não há atendimento na {dia_folga} (folga do estúdio). Escolha outro dia!', 'warning')
        return redirect(url_for('vitrine_estudio', slug=slug) + '#agendamento')

    data_iso = normalizar_data_iso(data)
    ocupado = Agendamento.query.filter(
        Agendamento.estudio_id == estudio.id,
        Agendamento.data.in_([data, data_iso]),
        Agendamento.horario == horario,
        Agendamento.status != 'Cancelado'
    ).first()

    if ocupado:
        flash(f'O horário das {horario} no dia {data_iso} já está reservado. Escolha outro!', 'warning')
        return redirect(url_for('vitrine_estudio', slug=slug) + '#agendamento')

    bloqueio = verificar_bloqueio_estudio(estudio.id, data_iso, horario)
    if bloqueio:
        motivo_texto = f" ({bloqueio.motivo})" if bloqueio.motivo else ""
        flash(f'O horário das {horario} está indisponível{motivo_texto}. Escolha outro!', 'warning')
        return redirect(url_for('vitrine_estudio', slug=slug) + '#agendamento')

    novo = Agendamento(
        estudio_id=estudio.id,
        cliente_nome=nome,
        cliente_whatsapp=whatsapp,
        servico_nome=servico,
        data=data_iso,
        horario=horario,
        enviado_whatsapp=False
    )
    db.session.add(novo)
    db.session.commit()

    session[f'pendente_wa_{estudio.id}'] = novo.id
    return redirect(url_for('vitrine_estudio', slug=slug, pendente_wa=novo.id) + '#agendamento')


@app.route('/s/<string:slug>/agendamento/<int:agendamento_id>/concluir-whatsapp', methods=['POST'])
def concluir_whatsapp_estudio(slug, agendamento_id):
    estudio = Estudio.query.filter_by(slug=slug).first_or_404()
    ag = Agendamento.query.filter_by(id=agendamento_id, estudio_id=estudio.id).first_or_404()
    ag.enviado_whatsapp = True
    db.session.commit()
    session.pop(f'pendente_wa_{estudio.id}', None)
    return jsonify({'ok': True})


# ================= PAINEL ADMIN ISOLADO DE CADA ESTÚDIO =================

@app.route('/admin')
@estudio_login_required
def admin(estudio):
    if session.get('notificacao_master_pendente') and session.get('whatsapp_novo_cadastro_url'):
        return redirect(url_for('etapa_whatsapp_cadastro'))

    agendamentos = Agendamento.query.filter_by(estudio_id=estudio.id).order_by(
        Agendamento.data.asc(), Agendamento.horario.asc()
    ).all()
    midias = Midia.query.filter_by(estudio_id=estudio.id).order_by(Midia.id.desc()).all()
    servicos = Servico.query.filter_by(estudio_id=estudio.id).order_by(Servico.id.asc()).all()
    bloqueios = BloqueioHorario.query.filter_by(estudio_id=estudio.id).order_by(
        BloqueioHorario.data.asc(), BloqueioHorario.horario.asc()
    ).all()

    whatsapp_confirmacao_url = session.pop('whatsapp_confirmacao_url', None)
    whatsapp_confirmacao_cliente = session.pop('whatsapp_confirmacao_cliente', None)
    whatsapp_novo_cadastro_url = session.pop('whatsapp_novo_cadastro_url', None)
    whatsapp_novo_cadastro_nome = session.pop('whatsapp_novo_cadastro_nome', None)
    metricas = calcular_metricas_e_alertas_admin(estudio, agendamentos, servicos)
    mapa_servicos = {s.nome.strip().lower(): extrair_valor_moeda(s.preco) for s in servicos}

    agendamentos_calendario_json = []
    for ag in agendamentos:
        data_iso = normalizar_data_iso(ag.data)
        valor_num = obter_valor_agendamento(ag, mapa_servicos)
        agendamentos_calendario_json.append({
            'id': ag.id,
            'cliente_nome': ag.cliente_nome,
            'servico_nome': ag.servico_nome,
            'data': data_iso,
            'horario': ag.horario,
            'status': ag.status,
            'valor_fmt': formatar_real_br(valor_num),
            'editar_detalhes_url': url_for('editar_detalhes_agendamento', agendamento_id=ag.id),
            'excluir_url': url_for('excluir_agendamento', agendamento_id=ag.id),
        })

    msg_renovar = (
        f"Olá! Sou *{estudio.dona_nome}* do estúdio *{estudio.nome}* (ID #{estudio.id}) no *ClickStudio*. "
        f"Gostaria de ativar/renovar minha assinatura mensal de {PRECO_MENSAL_SAAS}!"
    )
    link_renovar_wa = montar_link_whatsapp(WHATSAPP_SUPORTE, msg_renovar)

    return render_template(
        'admin.html',
        estudio=estudio,
        agendamentos=agendamentos,
        agendamentos_calendario_json=agendamentos_calendario_json,
        midias=midias,
        servicos=servicos,
        bloqueios=bloqueios,
        horarios=estudio.lista_horarios(),
        whatsapp_confirmacao_url=whatsapp_confirmacao_url,
        whatsapp_confirmacao_cliente=whatsapp_confirmacao_cliente,
        whatsapp_novo_cadastro_url=whatsapp_novo_cadastro_url,
        whatsapp_novo_cadastro_nome=whatsapp_novo_cadastro_nome,
        link_renovar_wa=link_renovar_wa,
        preco_mensal=PRECO_MENSAL_SAAS,
        **metricas
    )


@app.route('/admin/personalizar', methods=['POST'])
@estudio_login_required
def admin_personalizar(estudio):
    nome = request.form.get('nome', '').strip()
    whatsapp = request.form.get('whatsapp', '').strip()
    endereco = request.form.get('endereco', '').strip()
    cor_primaria = validar_cor_hex(request.form.get('cor_primaria'), estudio.cor_primaria)
    cor_secundaria = validar_cor_hex(request.form.get('cor_secundaria'), estudio.cor_secundaria)
    cor_fundo = validar_cor_hex(request.form.get('cor_fundo'), estudio.cor_fundo)

    dias_folga_lista = request.form.getlist('dias_folga')
    dias_folga_str = ','.join(d for d in dias_folga_lista if d in {'0', '1', '2', '3', '4', '5', '6'})

    if nome:
        estudio.nome = nome
    if whatsapp:
        estudio.whatsapp = whatsapp
    if endereco:
        estudio.endereco = endereco

    estudio.cor_primaria = cor_primaria
    estudio.cor_secundaria = cor_secundaria
    estudio.cor_fundo = cor_fundo
    estudio.dias_folga = dias_folga_str

    logo_arquivo = request.files.get('logo')
    if logo_arquivo and logo_arquivo.filename:
        ext = logo_arquivo.filename.rsplit('.', 1)[-1].lower() if '.' in logo_arquivo.filename else ''
        if ext in ALLOWED_IMAGES:
            if estudio.logo_caminho:
                antigo = os.path.join(BASE_DIR, 'static', estudio.logo_caminho.replace('/', os.sep))
                if os.path.exists(antigo):
                    try:
                        os.remove(antigo)
                    except OSError:
                        pass
            nome_logo = f"logo_{estudio.id}_{uuid.uuid4().hex}.{ext}"
            logo_arquivo.save(os.path.join(UPLOAD_FOTOS, nome_logo))
            estudio.logo_caminho = f"uploads/fotos/{nome_logo}"

    db.session.commit()
    flash('Identidade visual e configurações do estúdio atualizadas!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/agendamento/adicionar', methods=['POST'])
@estudio_login_required
def admin_adicionar_agendamento(estudio):
    nome = request.form.get('cliente_nome', '').strip()
    whatsapp = request.form.get('cliente_whatsapp', '').strip()
    servicos_cadastrados = Servico.query.filter_by(estudio_id=estudio.id).order_by(Servico.id.asc()).all()
    servico = resolver_servicos_selecionados(request.form, servicos_cadastrados)
    data = request.form.get('data', '').strip()
    horario = request.form.get('horario', '').strip()
    status_inicial = request.form.get('status', 'Confirmado').strip()

    if status_inicial not in ['Pendente', 'Confirmado']:
        status_inicial = 'Confirmado'

    if not all([nome, whatsapp, servico, data, horario]):
        flash('Preencha cliente, WhatsApp, pelo menos um serviço, data e horário.', 'danger')
        return redirect(url_for('admin'))

    if not data_valida_agendamento(data):
        flash('Informe uma data válida com ano completo.', 'warning')
        return redirect(url_for('admin'))

    data_iso = normalizar_data_iso(data)
    ocupado = Agendamento.query.filter(
        Agendamento.estudio_id == estudio.id,
        Agendamento.data.in_([data, data_iso]),
        Agendamento.horario == horario,
        Agendamento.status != 'Cancelado'
    ).first()

    if ocupado:
        flash(f'Já existe um agendamento ativo às {horario} no dia {data_iso} ({ocupado.cliente_nome}).', 'warning')
        return redirect(url_for('admin'))

    novo = Agendamento(
        estudio_id=estudio.id,
        cliente_nome=nome,
        cliente_whatsapp=whatsapp,
        servico_nome=servico,
        data=data_iso,
        horario=horario,
        status=status_inicial,
        enviado_whatsapp=True
    )
    db.session.add(novo)
    db.session.commit()

    dia_folga = verificar_folga_estudio(estudio, data_iso)
    aviso_extra = f' (lançado em dia de folga: {dia_folga})' if dia_folga else ''
    flash(f'Agendamento de {nome} lançado para {data_iso} às {horario}{aviso_extra}!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/agendamento/<int:agendamento_id>/editar-detalhes', methods=['POST'])
@estudio_login_required
def editar_detalhes_agendamento(estudio, agendamento_id):
    agendamento = Agendamento.query.filter_by(id=agendamento_id, estudio_id=estudio.id).first_or_404()

    cliente_nome = request.form.get('cliente_nome', '').strip()
    servico_nome = request.form.get('servico_nome', '').strip()
    data_raw = request.form.get('data', '').strip()
    horario = request.form.get('horario', '').strip()
    status = request.form.get('status', '').strip()

    if not servico_nome or not data_raw or not horario:
        flash('Preencha serviço, data e horário para salvar as alterações.', 'warning')
        return redirect(url_for('admin'))

    if not data_valida_agendamento(data_raw):
        flash('Informe uma data válida com ano completo.', 'warning')
        return redirect(url_for('admin'))

    data_iso = normalizar_data_iso(data_raw)
    if cliente_nome:
        agendamento.cliente_nome = cliente_nome
    agendamento.servico_nome = servico_nome
    agendamento.data = data_iso
    agendamento.horario = horario
    if status in ['Pendente', 'Confirmado', 'Concluido', 'Cancelado']:
        agendamento.status = status

    db.session.commit()
    flash(f'Agendamento de {agendamento.cliente_nome} atualizado com sucesso!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/agendamento/<int:agendamento_id>/excluir', methods=['POST'])
@estudio_login_required
def excluir_agendamento(estudio, agendamento_id):
    agendamento = Agendamento.query.filter_by(id=agendamento_id, estudio_id=estudio.id).first_or_404()
    nome_cliente = agendamento.cliente_nome
    db.session.delete(agendamento)
    db.session.commit()
    flash(f'Agendamento de {nome_cliente} excluído com sucesso.', 'info')
    return redirect(url_for('admin'))


@app.route('/admin/agendamento/<int:agendamento_id>/<string:novo_status>', methods=['POST'])
@estudio_login_required
def atualizar_agendamento(estudio, agendamento_id, novo_status):
    if novo_status not in ['Confirmado', 'Concluido', 'Cancelado']:
        return redirect(url_for('admin'))

    agendamento = Agendamento.query.filter_by(id=agendamento_id, estudio_id=estudio.id).first_or_404()
    agendamento.status = novo_status
    db.session.commit()

    if novo_status == 'Confirmado':
        mensagem_cliente = (
            f"Olá {agendamento.cliente_nome}! Seu agendamento no *{estudio.nome}* está *CONFIRMADO*! ✨\n\n"
            f"• *Serviço(s):* {agendamento.servico_nome}\n"
            f"• *Data:* {agendamento.data}\n"
            f"• *Horário:* {agendamento.horario}\n"
            f"• *Local:* {estudio.endereco}\n\n"
            f"Qualquer dúvida, estamos à disposição!"
        )
        link_cliente = montar_link_whatsapp(agendamento.cliente_whatsapp, mensagem_cliente)
        if link_cliente:
            session['whatsapp_confirmacao_url'] = link_cliente
            session['whatsapp_confirmacao_cliente'] = agendamento.cliente_nome
        flash(f'Agendamento de {agendamento.cliente_nome} confirmado!', 'success')
    else:
        flash(f'Agendamento atualizado para {novo_status}.', 'success')

    return redirect(url_for('admin'))


@app.route('/admin/bloqueio/adicionar', methods=['POST'])
@estudio_login_required
def adicionar_bloqueio(estudio):
    data_raw = request.form.get('data', '').strip()
    tipo_bloqueio = request.form.get('tipo_bloqueio', '').strip().lower()
    horario_raw = request.form.get('horario', '').strip()
    hora_inicio_raw = request.form.get('hora_inicio', '').strip()
    hora_fim_raw = request.form.get('hora_fim', '').strip()
    motivo = request.form.get('motivo', '').strip()

    if not data_raw:
        flash('Selecione a data para bloquear.', 'danger')
        return redirect(url_for('admin'))

    if not data_valida_agendamento(data_raw):
        flash('Informe uma data válida com ano completo.', 'warning')
        return redirect(url_for('admin'))

    data_iso = normalizar_data_iso(data_raw)
    hora_inicio_norm = None
    hora_fim_norm = None

    if tipo_bloqueio == 'dia_todo' or horario_raw == 'DIA_TODO':
        chave_horario = 'DIA_TODO'
    elif tipo_bloqueio == 'intervalo' or (hora_inicio_raw or hora_fim_raw):
        hora_inicio_norm = normalizar_hora_hhmm(hora_inicio_raw)
        hora_fim_norm = normalizar_hora_hhmm(hora_fim_raw)
        if not hora_inicio_norm or not hora_fim_norm:
            flash('Informe horário de início e fim válidos (ex.: 13:00 e 15:30).', 'danger')
            return redirect(url_for('admin'))
        if hora_em_minutos(hora_fim_norm) <= hora_em_minutos(hora_inicio_norm):
            flash('O horário de fim deve ser maior que o horário de início.', 'warning')
            return redirect(url_for('admin'))
        chave_horario = f"{hora_inicio_norm}-{hora_fim_norm}"
    else:
        if not horario_raw:
            flash('Selecione o horário, intervalo (início e fim) ou Dia inteiro para bloquear.', 'danger')
            return redirect(url_for('admin'))
        chave_horario = normalizar_hora_hhmm(horario_raw) or horario_raw

    ja_existe = BloqueioHorario.query.filter_by(
        estudio_id=estudio.id,
        data=data_iso,
        horario=chave_horario
    ).first()
    if ja_existe:
        flash('Esse bloqueio já está cadastrado para essa data.', 'warning')
        return redirect(url_for('admin'))

    novo = BloqueioHorario(
        estudio_id=estudio.id,
        data=data_iso,
        horario=chave_horario,
        hora_inicio=hora_inicio_norm,
        hora_fim=hora_fim_norm,
        motivo=motivo or 'Indisponível'
    )
    db.session.add(novo)
    db.session.commit()
    flash('Bloqueio adicionado com sucesso!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/bloqueio/excluir/<int:bloqueio_id>', methods=['POST'])
@estudio_login_required
def excluir_bloqueio(estudio, bloqueio_id):
    bloqueio = BloqueioHorario.query.filter_by(id=bloqueio_id, estudio_id=estudio.id).first_or_404()
    db.session.delete(bloqueio)
    db.session.commit()
    flash('Bloqueio removido!', 'info')
    return redirect(url_for('admin'))


@app.route('/admin/upload', methods=['POST'])
@estudio_login_required
def admin_upload(estudio):
    titulo = request.form.get('titulo', '').strip() or f'Trabalho {estudio.nome}'
    arquivo = request.files.get('arquivo')

    if not arquivo or arquivo.filename == '':
        flash('Selecione uma foto ou vídeo para enviar.', 'danger')
        return redirect(url_for('admin'))

    ext = arquivo.filename.rsplit('.', 1)[-1].lower() if '.' in arquivo.filename else ''
    nome_unico = f"est_{estudio.id}_{uuid.uuid4().hex}.{ext}"

    if ext in ALLOWED_IMAGES:
        arquivo.save(os.path.join(UPLOAD_FOTOS, nome_unico))
        caminho_relativo = f"uploads/fotos/{nome_unico}"
        tipo = 'foto'
    elif ext in ALLOWED_VIDEOS:
        arquivo.save(os.path.join(UPLOAD_VIDEOS, nome_unico))
        caminho_relativo = f"uploads/videos/{nome_unico}"
        tipo = 'video'
    else:
        flash('Formato inválido! Envie imagens (PNG, JPG, WEBP) ou vídeos (MP4, MOV, WEBM).', 'danger')
        return redirect(url_for('admin'))

    nova_midia = Midia(
        estudio_id=estudio.id,
        titulo=titulo,
        tipo=tipo,
        caminho=caminho_relativo
    )
    db.session.add(nova_midia)
    db.session.commit()
    flash('Publicação adicionada com sucesso ao seu site!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/midia/excluir/<int:midia_id>', methods=['POST'])
@estudio_login_required
def excluir_midia(estudio, midia_id):
    midia = Midia.query.filter_by(id=midia_id, estudio_id=estudio.id).first_or_404()
    caminho_fisico = os.path.join(BASE_DIR, 'static', midia.caminho.replace('/', os.sep))
    if os.path.exists(caminho_fisico):
        try:
            os.remove(caminho_fisico)
        except OSError:
            pass

    db.session.delete(midia)
    db.session.commit()
    flash('Mídia removida da galeria.', 'info')
    return redirect(url_for('admin'))


@app.route('/admin/servico/adicionar', methods=['POST'])
@estudio_login_required
def adicionar_servico(estudio):
    nome = request.form.get('nome', '').strip()
    preco = request.form.get('preco', '').strip()
    duracao = request.form.get('duracao', '').strip()

    if not all([nome, preco, duracao]):
        flash('Preencha nome, valor e duração do serviço.', 'danger')
        return redirect(url_for('admin'))

    novo = Servico(estudio_id=estudio.id, nome=nome, preco=preco, duracao=duracao)
    db.session.add(novo)
    db.session.commit()
    flash('Novo serviço adicionado ao seu catálogo!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/servico/editar/<int:servico_id>', methods=['POST'])
@estudio_login_required
def editar_servico(estudio, servico_id):
    servico = Servico.query.filter_by(id=servico_id, estudio_id=estudio.id).first_or_404()
    nome = request.form.get('nome', '').strip()
    preco = request.form.get('preco', '').strip()
    duracao = request.form.get('duracao', '').strip()

    if all([nome, preco, duracao]):
        servico.nome = nome
        servico.preco = preco
        servico.duracao = duracao
        db.session.commit()
        flash(f'Serviço "{servico.nome}" atualizado!', 'success')
    else:
        flash('Nome, valor e duração são obrigatórios.', 'danger')

    return redirect(url_for('admin'))


@app.route('/admin/servico/excluir/<int:servico_id>', methods=['POST'])
@estudio_login_required
def excluir_servico(estudio, servico_id):
    servico = Servico.query.filter_by(id=servico_id, estudio_id=estudio.id).first_or_404()
    db.session.delete(servico)
    db.session.commit()
    flash('Serviço removido do catálogo.', 'info')
    return redirect(url_for('admin'))


# ================= PAINEL SUPER ADMIN (MASTER DO SAAS) =================

@app.route('/master/login', methods=['GET', 'POST'])
def master_login():
    if session.get('master_logado'):
        return redirect(url_for('master'))

    if request.method == 'POST':
        usuario = request.form.get('usuario', '').strip()
        senha = request.form.get('senha', '')
        if usuario == MASTER_USER:
            try:
                if ph.verify(MASTER_HASH, senha):
                    session['master_logado'] = True
                    return redirect(url_for('master'))
            except VerifyMismatchError:
                pass
        flash('Credenciais master inválidas.', 'danger')

    return render_template('login.html', modo_master=True)


@app.route('/master/logout')
def master_logout():
    session.pop('master_logado', None)
    return redirect(url_for('landing'))


@app.route('/master')
@master_required
def master():
    estudios = Estudio.query.order_by(Estudio.id.desc()).all()
    ativos = sum(1 for e in estudios if e.status_assinatura == 'ativo' and e.assinatura_valida)
    em_teste = sum(1 for e in estudios if e.status_assinatura == 'teste' and e.assinatura_valida)
    mrr_estimado = ativos * 69.90

    return render_template(
        'master.html',
        estudios=estudios,
        ativos=ativos,
        em_teste=em_teste,
        mrr_estimado_fmt=formatar_real_br(mrr_estimado),
        preco_mensal=PRECO_MENSAL_SAAS,
        modo_master=True
    )


@app.route('/master/estudio/<int:estudio_id>/acessar', methods=['POST'])
@master_required
def master_acessar_estudio(estudio_id):
    estudio = Estudio.query.get_or_404(estudio_id)
    session['estudio_id'] = estudio.id
    flash(f'Suporte ativo: você entrou no painel de "{estudio.nome}" (ID #{estudio.id}).', 'info')
    return redirect(url_for('admin'))


@app.route('/master/estudio/<int:estudio_id>/editar', methods=['POST'])
@master_required
def master_editar_estudio(estudio_id):
    estudio = Estudio.query.get_or_404(estudio_id)

    nome = request.form.get('nome', '').strip()
    dona_nome = request.form.get('dona_nome', '').strip()
    whatsapp = request.form.get('whatsapp', '').strip()
    endereco = request.form.get('endereco', '').strip()
    usuario = request.form.get('usuario', '').strip().lower()
    nova_senha = request.form.get('nova_senha', '').strip()
    status_assinatura = request.form.get('status_assinatura', estudio.status_assinatura).strip()
    dias_validade = request.form.get('dias_validade', type=int)

    if not all([nome, dona_nome, whatsapp, endereco, usuario]):
        flash('Preencha todos os campos obrigatórios ao editar o estúdio.', 'danger')
        return redirect(url_for('master'))

    outro_usuario = Estudio.query.filter(Estudio.usuario == usuario, Estudio.id != estudio.id).first()
    if outro_usuario:
        flash('Esse nome de usuário já está sendo usado por outro estúdio.', 'warning')
        return redirect(url_for('master'))

    estudio.nome = nome
    estudio.dona_nome = dona_nome
    estudio.whatsapp = whatsapp
    estudio.endereco = endereco
    estudio.usuario = usuario

    if status_assinatura in {'teste', 'ativo', 'bloqueado'}:
        estudio.status_assinatura = status_assinatura

    if dias_validade is not None and dias_validade >= 0:
        estudio.expira_em = datetime.utcnow() + timedelta(days=dias_validade)

    if nova_senha:
        if len(nova_senha) < 6:
            flash('A nova senha deve ter pelo menos 6 caracteres.', 'warning')
            return redirect(url_for('master'))
        estudio.senha_hash = ph.hash(nova_senha)
        estudio.senha_suporte = nova_senha

    db.session.commit()
    flash(f'Cadastro de "{estudio.nome}" (ID #{estudio.id}) atualizado com sucesso!', 'success')
    return redirect(url_for('master'))


@app.route('/master/estudio/<int:estudio_id>/renovar', methods=['POST'])
@master_required
def master_renovar_estudio(estudio_id):
    estudio = Estudio.query.get_or_404(estudio_id)
    base = estudio.expira_em if (estudio.expira_em and estudio.expira_em > datetime.utcnow()) else datetime.utcnow()
    estudio.status_assinatura = 'ativo'
    estudio.expira_em = base + timedelta(days=30)
    db.session.commit()
    flash(f'Assinatura de "{estudio.nome}" (ID #{estudio.id}) ativada/renovada por +30 dias!', 'success')
    return redirect(url_for('master'))


@app.route('/master/estudio/<int:estudio_id>/bloquear', methods=['POST'])
@master_required
def master_bloquear_estudio(estudio_id):
    estudio = Estudio.query.get_or_404(estudio_id)
    estudio.status_assinatura = 'bloqueado'
    db.session.commit()
    flash(f'Acesso de "{estudio.nome}" (ID #{estudio.id}) pausado.', 'warning')
    return redirect(url_for('master'))


@app.route('/master/estudio/<int:estudio_id>/excluir', methods=['POST'])
@master_required
def master_excluir_estudio(estudio_id):
    estudio = Estudio.query.get_or_404(estudio_id)
    nome_excluido = estudio.nome

    Agendamento.query.filter_by(estudio_id=estudio.id).delete()
    Servico.query.filter_by(estudio_id=estudio.id).delete()
    BloqueioHorario.query.filter_by(estudio_id=estudio.id).delete()

    midias = Midia.query.filter_by(estudio_id=estudio.id).all()
    for m in midias:
        arq = os.path.join(BASE_DIR, 'static', m.caminho.replace('/', os.sep))
        if os.path.exists(arq):
            try:
                os.remove(arq)
            except OSError:
                pass
    Midia.query.filter_by(estudio_id=estudio.id).delete()

    if estudio.logo_caminho:
        logo_arq = os.path.join(BASE_DIR, 'static', estudio.logo_caminho.replace('/', os.sep))
        if os.path.exists(logo_arq):
            try:
                os.remove(logo_arq)
            except OSError:
                pass

    if session.get('estudio_id') == estudio.id:
        session.pop('estudio_id', None)

    db.session.delete(estudio)
    db.session.commit()
    flash(f'Estúdio "{nome_excluido}" (ID #{estudio_id}) e todos os seus dados foram excluídos.', 'info')
    return redirect(url_for('master'))


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        garantir_colunas_banco()
        fazer_backup_automatico()
    app.run(debug=True)