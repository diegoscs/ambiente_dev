-- Sentinela abre tambem o agendacliente (app de agendamento no DMC, 02/12/2026).
-- Sem canal proprio no Discord por enquanto: avisa so no #alertas.
insert into private.sentinela_sites (nome, url, canal)
values ('agendacliente', 'https://agendacliente.vercel.app', 'alertas')
on conflict (nome) do nothing;
