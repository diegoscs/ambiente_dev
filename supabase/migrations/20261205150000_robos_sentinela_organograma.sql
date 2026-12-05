-- Sentinela abre tambem o organograma (app de cliente no DMC, 05/12/2026).
-- Sem canal proprio no Discord por enquanto: avisa so no #alertas.
insert into private.sentinela_sites (nome, url, canal)
values ('organograma', 'https://organograma-inovector.vercel.app', 'alertas')
on conflict (nome) do nothing;
