import asyncio
import aiohttp
import json
import logging
from typing import Dict, Any, Optional, Union, List
from datetime import datetime, timedelta, timezone

import discord
from redbot.core import commands, Config, checks
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import box, pagify
from redbot.core.utils.predicates import MessagePredicate

log = logging.getLogger("red.jellyfincog")

# Jellyfin 12.0 (fost 10.12) dezactivează implicit EnableLegacyAuthorization, ceea ce
# elimină suportul pentru header-ele vechi X-Emby-Authorization / X-Emby-Token /
# X-MediaBrowser-Token. Noul standard este header-ul "Authorization" cu schema
# "MediaBrowser", acceptat atât de serverele vechi (10.x) cât și de cele noi (12.x).
def _build_mediabrowser_auth_header(token: Optional[str] = None) -> str:
    """Construiește valoarea header-ului Authorization în formatul MediaBrowser"""
    parts = [
        'Client="RedBot"',
        'Device="RedBot"',
        'DeviceId="redbot-jellyfin"',
        'Version="1.0.0"'
    ]
    if token:
        parts.append(f'Token="{token}"')
    return "MediaBrowser " + ", ".join(parts)

class JellyfinCog(commands.Cog):
    """Cog pentru gestionarea utilizatorilor pe servere Jellyfin multiple"""
    
    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=1584538810)
        
        default_global = {
            "servers": {},
            "users": {}  # Format: {"discord_user_id": {"server_name": {"jellyfin_username": {"data": "...", "created_at": "timestamp", "jellyfin_id": "id", "status": "active"}}}}
        }
        
        default_guild = {
            "enabled": False,
            "server_roles": {},  # Format: {"server_name": role_id}
            "notification_channel": None,  # Channel pentru notificări automatice
            "auto_cleanup_enabled": True   # Activează/dezactivează cleanup-ul automat
        }
        
        self.config.register_global(**default_global)
        self.config.register_guild(**default_guild)
        
        # Task pentru verificarea zilnică
        self.cleanup_task = None
        self.bot.loop.create_task(self._start_cleanup_task())
        
    def cog_unload(self):
        """Oprește task-ul când cog-ul este descărcat"""
        if self.cleanup_task:
            self.cleanup_task.cancel()
    
    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        """Event care se declanșează când un membru părăsește serverul Discord - șterge toate conturile Jellyfin"""
        try:
            users_data = await self.config.users()
            user_id_str = str(member.id)
            
            # Verifică dacă utilizatorul are conturi Jellyfin
            if user_id_str not in users_data:
                log.info(f"Membru {member} a părăsit serverul dar nu avea conturi Jellyfin")
                return
            
            log.info(f"=== MEMBRU PĂRĂSEȘTE SERVERUL - ȘTERGERE CONTURI ===")
            log.info(f"Utilizator: {member} (ID: {member.id})")
            log.info(f"Guild: {member.guild.name}")
            
            servers_config = await self.config.servers()
            total_deleted = 0
            
            # Parcurge toate serverele Jellyfin ale utilizatorului
            for server_name, server_users in list(users_data[user_id_str].items()):
                if server_name not in servers_config:
                    log.warning(f"  Server {server_name} nu mai există în config, skip")
                    continue
                
                server_config = servers_config[server_name]
                log.info(f"\n  📡 Conectare la server: {server_name}")
                
                # Obține token de autentificare
                token = await self._get_jellyfin_auth_token(
                    server_config["url"],
                    server_config["admin_user"],
                    server_config["admin_password"]
                )
                
                if not token:
                    log.error(f"  ❌ Nu s-a putut obține token pentru {server_name}")
                    continue
                
                # Șterge fiecare utilizator Jellyfin
                for jellyfin_username, user_info in list(server_users.items()):
                    jellyfin_id = user_info.get("jellyfin_id")
                    
                    if not jellyfin_id:
                        log.warning(f"    ⚠️ {jellyfin_username} - nu are jellyfin_id")
                        continue
                    
                    log.info(f"    🗑️ Ștergere: {jellyfin_username}")
                    
                    # Șterge de pe serverul Jellyfin
                    success = await self._delete_jellyfin_user(
                        server_config["url"],
                        token,
                        jellyfin_id
                    )
                    
                    if success:
                        log.info(f"    ✅ {jellyfin_username} șters de pe Jellyfin")
                        total_deleted += 1
                    else:
                        log.error(f"    ❌ Eșec la ștergerea lui {jellyfin_username}")
            
            # Șterge complet utilizatorul din tracking
            if user_id_str in users_data:
                del users_data[user_id_str]
                await self.config.users.set(users_data)
                log.info(f"\n  🗑️ Tracking șters complet pentru {member}")
            
            log.info(f"\n✅ Procesare completă: {total_deleted} conturi Jellyfin șterse")
            log.info(f"=== FINAL ===\n")
            
        except Exception as e:
            log.error(f"Eroare în on_member_remove: {e}", exc_info=True)
    
    async def _start_cleanup_task(self):
        """Pornește task-ul de cleanup zilnic"""
        await self.bot.wait_until_ready()
        self.cleanup_task = self.bot.loop.create_task(self._daily_cleanup_loop())
    
    async def _daily_cleanup_loop(self):
        """Loop principal pentru verificarea zilnică"""
        while True:
            try:
                await asyncio.sleep(24 * 60 * 60)  # Așteaptă 24 de ore
                await self._check_inactive_users()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error(f"Eroare în daily cleanup loop: {e}")
                await asyncio.sleep(60 * 60)  # Încearcă din nou în 1 oră
    
    async def _get_jellyfin_auth_token(self, server_url: str, username: str, password: str) -> Optional[str]:
        """Obține token-ul de autentificare pentru serverul Jellyfin"""
        auth_url = f"{server_url}/Users/AuthenticateByName"
        
        auth_data = {
            "Username": username,
            "Pw": password,
            "PasswordMd5": ""
        }
        
        headers = {
            "Content-Type": "application/json",
            "Authorization": _build_mediabrowser_auth_header()
        }
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(auth_url, json=auth_data, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data.get("AccessToken")
                    else:
                        log.error(f"Autentificare eșuată pentru {server_url}: {resp.status}")
                        return None
        except Exception as e:
            log.error(f"Eroare la autentificare {server_url}: {e}")
            return None
    
    async def _get_user_last_activity(self, server_url: str, token: str, user_id: str) -> Optional[datetime]:
        """Obține ultima activitate a unui utilizator (ultima vizionare)"""
        # Încearcă să obțină ultimele items vizionate
        items_url = f"{server_url}/Users/{user_id}/Items"
        
        params = {
            "SortBy": "DatePlayed",
            "SortOrder": "Descending",
            "Limit": "1",
            "Filters": "IsPlayed",
            "Recursive": "true",
            "Fields": "DateLastSaved"
        }
        
        headers = {
            "Authorization": _build_mediabrowser_auth_header(token)
        }
        
        try:
            async with aiohttp.ClientSession() as session:
                # Încearcă să obțină ultimul item vizionat
                async with session.get(items_url, params=params, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("Items", [])
                        if items and len(items) > 0:
                            # Caută UserData pentru DateLastSaved
                            user_data = items[0].get("UserData", {})
                            last_played_str = user_data.get("LastPlayedDate")
                            
                            if last_played_str:
                                # Convertește la datetime naive
                                dt = datetime.fromisoformat(last_played_str.replace("Z", "+00:00"))
                                return dt.replace(tzinfo=None)
                
                # Dacă nu găsim activitate de playback, verificăm când s-a creat utilizatorul
                user_url = f"{server_url}/Users/{user_id}"
                async with session.get(user_url, headers=headers, timeout=10) as user_resp:
                    if user_resp.status == 200:
                        user_info = await user_resp.json()
                        # Folosim LastLoginDate sau LastActivityDate ca fallback
                        last_login_str = user_info.get("LastLoginDate") or user_info.get("LastActivityDate")
                        if last_login_str:
                            dt = datetime.fromisoformat(last_login_str.replace("Z", "+00:00"))
                            return dt.replace(tzinfo=None)
                
                return None
        except Exception as e:
            log.error(f"Eroare la obținerea ultimei activități pentru user {user_id}: {e}")
            return None
    
    async def _delete_jellyfin_user(self, server_url: str, token: str, user_id: str) -> bool:
        """Șterge un utilizator Jellyfin"""
        delete_url = f"{server_url}/Users/{user_id}"
    
        headers = {"Authorization": _build_mediabrowser_auth_header(token)}
    
        try:
            async with aiohttp.ClientSession() as session:
                log.info(f"Ștergere utilizator {user_id} de la {delete_url}")
                async with session.delete(delete_url, headers=headers, timeout=10) as resp:
                    log.info(f"Status DELETE user: {resp.status}")
                    if resp.status == 204 or resp.status == 200:
                        log.info("✅ Utilizator șters cu succes")
                        return True
                    elif resp.status == 404:
                        # Utilizatorul nu mai există deja pe server (ex: șters manual,
                        # sau intrare orfană rămasă din tracking). Scopul e deja atins,
                        # deci tratăm ca succes ca să se poată curăța și tracking-ul local.
                        log.warning(f"⚠️ Utilizatorul {user_id} nu mai există pe server (404) - "
                                    f"îl consider deja șters și curăț tracking-ul local")
                        return True
                    else:
                        error_text = await resp.text()
                        log.error(f"DELETE a returnat {resp.status}: {error_text}")
                        return False
        except Exception as e:
            log.error(f"Eroare la ștergerea utilizatorului: {e}", exc_info=True)
    
        return False
    
    async def _check_and_remove_role(self, discord_user_id: int, server_name: str):
        """Verifică dacă utilizatorul mai are conturi active pe serverul Jellyfin și elimină rolul dacă nu"""
        try:
            discord_user_id = int(discord_user_id)  # cheile din Config sunt text
            users_data = await self.config.users()
            user_id_str = str(discord_user_id)
            
            # Determină câte conturi ACTIVE mai are pe acest server.
            # IMPORTANT: dacă intrarea nu mai există deloc în tracking (a fost ștearsă
            # complet, ceea ce e cazul normal când era singurul cont de pe acel server),
            # asta înseamnă tot "zero conturi active" - deci rolul tot trebuie eliminat.
            # Nu ieșim din funcție doar pentru că tracking-ul a fost deja curățat.
            active_users = []
            if user_id_str in users_data and server_name in users_data[user_id_str]:
                server_users = users_data[user_id_str][server_name]
                active_users = [username for username, data in server_users.items() 
                              if data.get("status", "active") != "deleted"]
                total_accounts = len(server_users)
            else:
                total_accounts = 0
            
            log.info(f"Verificare roluri pentru user {discord_user_id} pe {server_name}")
            log.info(f"  Conturi active: {len(active_users)} din {total_accounts}")
            
            # Dacă nu mai are niciun cont activ, elimină rolul din toate guild-urile
            if len(active_users) == 0:
                log.info(f"  ⚠️ Nu mai are conturi active, eliminare rol...")
                
                # Găsește toate guild-urile unde este configurat acest server
                all_guilds = await self.config.all_guilds()
                
                for guild_id, guild_config in all_guilds.items():
                    server_roles = guild_config.get("server_roles", {})
                    
                    if server_name not in server_roles:
                        continue
                    
                    role_id = server_roles[server_name]
                    guild = self.bot.get_guild(guild_id)
                    
                    if not guild:
                        continue
                    
                    member = guild.get_member(discord_user_id)
                    if not member:
                        continue
                    
                    role = guild.get_role(role_id)
                    if not role:
                        continue
                    
                    if role in member.roles:
                        try:
                            await member.remove_roles(role, reason=f"Nu mai are conturi active pe {server_name}")
                            log.info(f"  ✅ Rol {role.name} eliminat din {guild.name}")
                        except discord.Forbidden:
                            log.error(f"  ❌ Nu am permisiuni să elimin rolul {role.name}")
                        except discord.HTTPException as e:
                            log.error(f"  ❌ Eroare la eliminarea rolului: {e}")
                    else:
                        log.info(f"  ℹ️ Utilizatorul nu avea rolul {role.name}")
            else:
                log.info(f"  ✅ Mai are {len(active_users)} conturi active, păstrează rolul")
                
        except Exception as e:
            log.error(f"Eroare în _check_and_remove_role: {e}", exc_info=True)
    
    async def _check_inactive_users(self):
        """Verifică utilizatorii inactivi și îi gestionează"""
        log.info("=== ÎNCEPE VERIFICAREA INACTIVITĂȚII ===")
        
        servers = await self.config.servers()
        users = await self.config.users()
        
        log.info(f"Servere configurate: {len(servers)}")
        log.info(f"Utilizatori în tracking: {len(users)}")
        
        now = datetime.now()
        seven_days_ago = now - timedelta(days=7)
        ninety_days_ago = now - timedelta(days=90)
        
        log.info(f"Data curentă: {now}")
        log.info(f"Limită 7 zile (utilizatori noi fără login): {seven_days_ago}")
        log.info(f"Limită 90 zile (ștergere inactivitate): {ninety_days_ago}")
        
        total_checked = 0
        total_deleted = 0
        
        for discord_user_id, user_servers in list(users.items()):
            log.info(f"\n--- Verificare utilizator Discord ID: {discord_user_id} ---")
            
            for server_name, server_users in list(user_servers.items()):
                log.info(f"  Server: {server_name}")
                
                if server_name not in servers:
                    log.warning(f"  ⚠️ Server {server_name} nu mai există în configurație, skip")
                    continue
                
                server_config = servers[server_name]
                log.info(f"  Conectare la: {server_config['url']}")
                
                token = await self._get_jellyfin_auth_token(
                    server_config["url"],
                    server_config["admin_user"],
                    server_config["admin_password"]
                )
                
                if not token:
                    log.error(f"  ❌ Nu s-a putut obține token pentru {server_name}")
                    continue
                
                log.info(f"  ✅ Token obținut cu succes")
                
                for jellyfin_username, user_data in list(server_users.items()):
                    total_checked += 1
                    jellyfin_id = user_data.get("jellyfin_id")
                    
                    log.info(f"\n    👤 Utilizator Jellyfin: {jellyfin_username}")
                    log.info(f"       ID: {jellyfin_id}")
                    
                    if not jellyfin_id:
                        log.warning(f"       ⚠️ Nu există jellyfin_id, skip")
                        continue
                    
                    # Obține ultima activitate
                    last_activity = await self._get_user_last_activity(
                        server_config["url"], token, jellyfin_id
                    )
                    
                    if not last_activity:
                        log.warning(f"       ⚠️ Nu s-a putut obține last_activity")
                        # Dacă nu putem obține activitatea, folosim data creării
                        created_at_str = user_data.get("created_at")
                        if created_at_str:
                            created_at = datetime.fromisoformat(created_at_str)
                            if created_at.tzinfo is not None:
                                created_at = created_at.replace(tzinfo=None)
                            last_activity = created_at
                            log.info(f"       📅 Folosim created_at ca fallback: {created_at}")
                            
                            # Verificăm dacă utilizatorul nu s-a conectat niciodată
                            # Dacă last_activity == created_at, înseamnă că nu are istoric de vizionare
                            days_since_creation = (now - created_at).days
                            log.info(f"       📊 Zile de la creare: {days_since_creation}")
                            
                            # Dacă utilizatorul a fost creat acum 7+ zile și nu s-a conectat niciodată
                            if created_at <= seven_days_ago:
                                log.info(f"       🗑️ UTILIZATOR FĂRĂ LOGIN - Șters (>7 zile fără conectare)")
                                
                                success = await self._delete_jellyfin_user(
                                    server_config["url"], token, jellyfin_id
                                )
                                
                                if success:
                                    log.info(f"       ✅ Utilizator șters cu succes (niciodată conectat)")
                                    
                                    # Trimite notificare specială pentru utilizatori fără login
                                    await self._send_cleanup_notification(
                                        server_name, jellyfin_username, discord_user_id, "deleted_no_login", created_at
                                    )
                                    
                                    # Șterge complet din tracking
                                    del users[str(discord_user_id)][server_name][jellyfin_username]
                                    
                                    # Dacă nu mai are utilizatori pe acest server, șterge server-ul
                                    if not users[str(discord_user_id)][server_name]:
                                        del users[str(discord_user_id)][server_name]
                                    
                                    # Dacă nu mai are niciun utilizator, șterge user-ul complet
                                    if not users[str(discord_user_id)]:
                                        del users[str(discord_user_id)]
                                    
                                    await self.config.users.set(users)
                                    total_deleted += 1
                                    log.info(f"       🗑️ Utilizator șters complet din tracking")
                                    
                                    # Verifică și elimină rolul dacă nu mai are conturi active
                                    await self._check_and_remove_role(discord_user_id, server_name)
                                else:
                                    log.error(f"       ❌ Ștergerea a eșuat")
                                continue  # Trecem la următorul utilizator
                        else:
                            log.error(f"       ❌ Nu există nici created_at, skip complet")
                            continue
                    else:
                        log.info(f"       📅 Last activity găsit: {last_activity}")
                    
                    # Calculează zilele de inactivitate
                    days_inactive = (now - last_activity).days
                    log.info(f"       ⏰ Zile de inactivitate: {days_inactive}")
                    
                    # Verifică dacă trebuie șters (90+ zile)
                    if last_activity <= ninety_days_ago:
                        log.info(f"       🗑️ TREBUIE ȘTERS (>90 zile)")
                        
                        success = await self._delete_jellyfin_user(
                            server_config["url"], token, jellyfin_id
                        )
                        
                        if success:
                            log.info(f"       ✅ Utilizator șters cu succes")
                            
                            # Trimite notificare
                            await self._send_cleanup_notification(
                                server_name, jellyfin_username, discord_user_id, "deleted", last_activity
                            )
                            
                            # Șterge complet din tracking
                            del users[str(discord_user_id)][server_name][jellyfin_username]
                            
                            # Dacă nu mai are utilizatori pe acest server, șterge server-ul
                            if not users[str(discord_user_id)][server_name]:
                                del users[str(discord_user_id)][server_name]
                            
                            # Dacă nu mai are niciun utilizator, șterge user-ul complet
                            if not users[str(discord_user_id)]:
                                del users[str(discord_user_id)]
                            
                            await self.config.users.set(users)
                            total_deleted += 1
                            log.info(f"       🗑️ Utilizator șters complet din tracking")
                            
                            # Verifică și elimină rolul dacă nu mai are conturi active
                            await self._check_and_remove_role(discord_user_id, server_name)
                        else:
                            log.error(f"       ❌ Ștergerea a eșuat")
                    else:
                        log.info(f"       ✅ Nu necesită acțiuni (zile inactive: {days_inactive})")
        
        log.info(f"\n=== VERIFICARE COMPLETATĂ ===")
        log.info(f"Total verificați: {total_checked}")
        log.info(f"Total șterși: {total_deleted}")
    
    async def _send_cleanup_notification(self, server_name: str, jellyfin_username: str, discord_user_id: int, action: str, last_activity: datetime):
        """Trimite notificare despre acțiunea de cleanup"""
        log.info(f"=== TRIMITERE NOTIFICARE ===")
        log.info(f"Server: {server_name}, User: {jellyfin_username}, Action: {action}")
    
        # Determină textele și culorile în funcție de acțiune
        if action == "deleted_no_login":
            color = 0xff6b6b
            action_text = "șters (niciodată conectat)"
            icon = "🚫"
        else:  # deleted
            color = 0xff0000
            action_text = "șters"
            icon = "🗑️"
    
        days_inactive = (datetime.now() - last_activity).days
    
        # Încearcă să trimită DM utilizatorului
        try:
            discord_user = await self.bot.fetch_user(discord_user_id)
            discord_user_name = str(discord_user)
            log.info(f"  ✅ Utilizator Discord găsit: {discord_user_name}")
        
            # Creează embed pentru DM
            dm_embed = discord.Embed(
                title=f"{icon} Contul tău Jellyfin a fost {action_text}",
                color=color,
                timestamp=datetime.now()
            )
        
            dm_embed.add_field(name="🖥️ Server", value=server_name, inline=True)
            dm_embed.add_field(name="👤 Username Jellyfin", value=jellyfin_username, inline=True)
            
            if action == "deleted_no_login":
                dm_embed.add_field(name="📅 Creat la", value=last_activity.strftime("%d.%m.%Y %H:%M"), inline=False)
                dm_embed.add_field(name="⏰ Zile de la creare", value=str(days_inactive), inline=True)
                dm_embed.add_field(
                    name="🚫 Cont șters - Niciodată folosit",
                    value=f"Contul tău a fost șters deoarece nu te-ai conectat la el în **7 zile** de la creare.\n\nDacă ai nevoie de un nou cont, te rog contactează administratorii.",
                    inline=False
                )
            else:
                dm_embed.add_field(name="⏰ Zile de inactivitate", value=str(days_inactive), inline=True)
                dm_embed.add_field(name="📅 Ultima activitate", value=last_activity.strftime("%d.%m.%Y %H:%M"), inline=False)
                dm_embed.add_field(
                    name="🗑️ Cont șters",
                    value="Contul tău a fost șters definitiv din cauza inactivității prelungite (90+ zile). Dacă dorești un nou cont, contactează administratorii.",
                    inline=False
                )
        
            dm_embed.add_field(
                name="🤖 Mesaj automat",
                value="*Acest mesaj a fost generat automat. Te rugăm să nu răspunzi la această conversație.*",
                inline=False
            )
        
            dm_embed.set_footer(text="Cleanup automat Jellyfin")
        
            try:
                log.info(f"  📤 Trimit DM către {discord_user_name}...")
                await discord_user.send(embed=dm_embed)
                log.info(f"  ✅ DM trimis cu succes!")
            except discord.Forbidden:
                log.warning(f"  ⚠️ Utilizatorul {discord_user_name} are DM-urile închise")
            except Exception as e:
                log.error(f"  ❌ Eroare la trimiterea DM: {e}")
        except discord.NotFound:
            discord_user_name = f"Utilizator necunoscut (ID: {discord_user_id})"
            log.warning(f"  ⚠️ Utilizatorul Discord nu a fost găsit: {discord_user_id}")
        except Exception as e:
            discord_user_name = f"Utilizator necunoscut (ID: {discord_user_id})"
            log.error(f"  ❌ Eroare la obținerea utilizatorului Discord: {e}")
    
        # Caută toate guild-urile unde este configurat acest server
        all_guilds = await self.config.all_guilds()
        log.info(f"Total guilds în config: {len(all_guilds)}")
    
        for guild_id, guild_config in all_guilds.items():
            log.info(f"\n  Verificare guild {guild_id}:")
        
            cleanup_enabled = guild_config.get("auto_cleanup_enabled", True)
            log.info(f"    Cleanup enabled: {cleanup_enabled}")
        
            if not cleanup_enabled:
                log.info(f"    ⚠️ Cleanup dezactivat pe acest guild, skip")
                continue
            
            notification_channel_id = guild_config.get("notification_channel")
            log.info(f"    Notification channel ID: {notification_channel_id}")
        
            if not notification_channel_id:
                log.warning(f"    ⚠️ Nu există canal de notificări setat, skip")
                continue
        
            guild = self.bot.get_guild(guild_id)
            if not guild:
                log.error(f"    ❌ Guild-ul {guild_id} nu a fost găsit")
                continue
        
            log.info(f"    ✅ Guild găsit: {guild.name}")
        
            channel = guild.get_channel(notification_channel_id)
            if not channel:
                log.error(f"    ❌ Canalul {notification_channel_id} nu a fost găsit în guild")
                continue
        
            log.info(f"    ✅ Canal găsit: #{channel.name}")
        
            # Creează embed pentru canalul public
            channel_embed = discord.Embed(
                title=f"{icon} Utilizator {action_text}",
                color=color,
                timestamp=datetime.now()
            )
        
            channel_embed.add_field(name="👤 Utilizator Discord", value=discord_user_name, inline=True)
            channel_embed.add_field(name="🎬 Utilizator Jellyfin", value=jellyfin_username, inline=True)
            channel_embed.add_field(name="🖥️ Server", value=server_name, inline=True)
            
            if action == "deleted_no_login":
                channel_embed.add_field(name="📅 Creat la", value=last_activity.strftime("%d.%m.%Y %H:%M"), inline=False)
                channel_embed.add_field(name="⏰ Zile de la creare", value=str(days_inactive), inline=True)
                channel_embed.add_field(name="ℹ️ Notă", value="Utilizatorul nu s-a conectat niciodată (șters după 7 zile)", inline=False)
            else:
                channel_embed.add_field(name="📅 Ultima activitate", value=last_activity.strftime("%d.%m.%Y %H:%M"), inline=False)
                channel_embed.add_field(name="⏰ Zile inactive", value=str(days_inactive), inline=True)
        
            channel_embed.set_footer(text="Cleanup automat Jellyfin")
        
            try:
                log.info(f"    📤 Trimit mesaj în #{channel.name}...")
                await channel.send(embed=channel_embed)
                log.info(f"    ✅ Mesaj trimis cu succes!")
            except discord.Forbidden:
                log.error(f"    ❌ Nu am permisiuni să trimit mesaj în #{channel.name}")
            except Exception as e:
                log.error(f"    ❌ Eroare la trimiterea notificării: {e}", exc_info=True)
    
        log.info(f"=== NOTIFICARE COMPLETATĂ ===\n")
    
    async def _create_jellyfin_user(self, server_url: str, token: str, username: str, password: str) -> Dict[str, Any]:
        """Creează un utilizator pe serverul Jellyfin"""
        create_url = f"{server_url}/Users/New"
        
        user_data = {
            "Name": username,
            "Password": password,
            "PasswordResetRequired": False,
            "IsAdministrator": False,
            "IsHidden": False,
            "IsDisabled": False,
            "EnableUserPreferenceAccess": True,
            "EnableRemoteControlOfOtherUsers": False,
            "EnableSharedDeviceControl": False,
            "EnableRemoteAccess": True,
            "EnableLiveTvManagement": False,
            "EnableLiveTvAccess": True,
            "EnableMediaPlayback": True,
            "EnableAudioPlaybackTranscoding": True,
            "EnableVideoPlaybackTranscoding": True,
            "EnablePlaybackRemuxing": True,
            "EnableContentDeletion": False,
            "EnableContentDeletionFromFolders": [],
            "EnableContentDownloading": False,
            "EnableSyncTranscoding": True,
            "EnableMediaConversion": True,
            "EnabledDevices": [],
            "EnableAllDevices": True,
            "EnabledChannels": [],
            "EnableAllChannels": True,
            "EnabledFolders": [],
            "EnableAllFolders": True,
            "InvalidLoginAttemptCount": 0,
            "EnablePublicSharing": False,
            "RemoteClientBitrateLimit": 0,
            "AuthenticationProviderId": "",
            "PasswordResetProviderId": ""
        }
        
        headers = {
            "Content-Type": "application/json",
            "Authorization": _build_mediabrowser_auth_header(token)
        }
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(create_url, json=user_data, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return {"success": True, "user_id": data.get("Id"), "message": "Utilizator creat cu succes"}
                    else:
                        error_text = await resp.text()
                        return {"success": False, "error": f"Status {resp.status}: {error_text}"}
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    async def _get_jellyfin_users(self, server_url: str, token: str) -> Optional[List[Dict[str, Any]]]:
        """Obține lista tuturor utilizatorilor reali de pe un server Jellyfin"""
        users_url = f"{server_url}/Users"
        headers = {"Authorization": _build_mediabrowser_auth_header(token)}

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(users_url, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    else:
                        error_text = await resp.text()
                        log.error(f"Eroare la listarea utilizatorilor Jellyfin: {resp.status} - {error_text}")
                        return None
        except Exception as e:
            log.error(f"Eroare la conectarea pentru listarea utilizatorilor: {e}", exc_info=True)
            return None

    async def _find_jellyfin_user_by_name(self, server_url: str, token: str, username: str) -> Optional[Dict[str, Any]]:
        """Caută un utilizator Jellyfin după nume (case-insensitive) direct pe server"""
        all_users = await self._get_jellyfin_users(server_url, token)
        if all_users is None:
            return None

        username_lower = username.lower()
        for user in all_users:
            if user.get("Name", "").lower() == username_lower:
                return user
        return None

    async def _add_user_to_tracking(self, discord_user_id: int, server_name: str, jellyfin_username: str, jellyfin_id: str):
        """Adaugă utilizatorul la sistemul de tracking"""
        users = await self.config.users()
        user_id_str = str(discord_user_id)
        
        if user_id_str not in users:
            users[user_id_str] = {}
        
        if server_name not in users[user_id_str]:
            users[user_id_str][server_name] = {}
        
        users[user_id_str][server_name][jellyfin_username] = {
            "created_at": datetime.now().isoformat(),
            "server_name": server_name,
            "jellyfin_id": jellyfin_id,
            "status": "active"
        }
        
        await self.config.users.set(users)
    
    async def _get_user_by_jellyfin_username(self, jellyfin_username: str) -> Optional[Dict[str, Any]]:
        """Găsește utilizatorul Discord după username-ul Jellyfin (doar utilizatori activi)"""
        users = await self.config.users()
        
        for discord_user_id, user_data in users.items():
            for server_name, server_users in user_data.items():
                if jellyfin_username in server_users:
                    user_info = server_users[jellyfin_username]
                    # Returnează doar dacă utilizatorul este activ
                    if user_info.get("status", "active") == "active":
                        return {
                            "discord_user_id": int(discord_user_id),
                            "server_name": server_name,
                            "jellyfin_username": jellyfin_username,
                            "created_at": user_info["created_at"],
                            "jellyfin_id": user_info.get("jellyfin_id"),
                            "status": "active"
                        }
        return None
    
    async def _assign_role(self, guild: discord.Guild, member: discord.Member, server_name: str):
        """Atribuie rolul corespunzător utilizatorului"""
        server_roles = await self.config.guild(guild).server_roles()
        
        if server_name in server_roles:
            role_id = server_roles[server_name]
            role = guild.get_role(role_id)
            
            if role:
                try:
                    await member.add_roles(role, reason=f"Utilizator creat pe serverul Jellyfin: {server_name}")
                    return True
                except discord.Forbidden:
                    log.error(f"Nu am permisiuni să atribui rolul {role.name}")
                except discord.HTTPException as e:
                    log.error(f"Eroare la atribuirea rolului: {e}")
            else:
                log.error(f"Rolul cu ID {role_id} nu a fost găsit")
        
        return False
    
    @commands.group(name="server", aliases=["srv"])
    @checks.is_owner()
    async def server(self, ctx):
        """Comenzi pentru gestionarea serverelor Jellyfin"""
        pass
    
    @server.command(name="addserver")
    @checks.is_owner()
    async def add_server(self, ctx, nume_server: str, url: str, admin_user: str, admin_password: str, *, rol: discord.Role = None):
        """
        Adaugă un server Jellyfin cu rol opțional
        
        Usage: .server addserver <nume_server> <url> <admin_user> <admin_password> [rol]
        Exemplu: .server addserver server1 http://192.168.1.100:8096 admin parola123 @JellyfinUsers
        """
        # Verifică dacă URL-ul este valid și se poate conecta
        token = await self._get_jellyfin_auth_token(url, admin_user, admin_password)
        
        if not token:
            await ctx.send("❌ Nu s-a putut conecta la serverul Jellyfin. Verifică URL-ul și credențialele.")
            return
        
        servers = await self.config.servers()
        servers[nume_server] = {
            "url": url,
            "admin_user": admin_user,
            "admin_password": admin_password
        }
        await self.config.servers.set(servers)
        
        # Dacă s-a specificat un rol, îl salvăm
        if rol:
            server_roles = await self.config.guild(ctx.guild).server_roles()
            server_roles[nume_server] = rol.id
            await self.config.guild(ctx.guild).server_roles.set(server_roles)
        
        success_msg = f"✅ Serverul **{nume_server}** a fost adăugat cu succes!"
        if rol:
            success_msg += f"\n🎭 Rol atribuit: {rol.mention}"
        
        await ctx.send(success_msg)
    
    @server.command(name="setchannel")
    @checks.admin_or_permissions(manage_channels=True)
    async def set_notification_channel(self, ctx, channel: discord.TextChannel):
        """Setează canalul pentru notificări de cleanup automat"""
        await self.config.guild(ctx.guild).notification_channel.set(channel.id)
        await ctx.send(f"✅ Canalul pentru notificări a fost setat la {channel.mention}")
    
    @server.command(name="removechannel")
    @checks.admin_or_permissions(manage_channels=True)
    async def remove_notification_channel(self, ctx):
        """Elimină canalul pentru notificări"""
        await self.config.guild(ctx.guild).notification_channel.set(None)
        await ctx.send("✅ Canalul pentru notificări a fost eliminat")
    
    @server.command(name="togglecleanup")
    @checks.admin_or_permissions(manage_guild=True)
    async def toggle_cleanup(self, ctx):
        """Activează/dezactivează cleanup-ul automat pe acest server"""
        current = await self.config.guild(ctx.guild).auto_cleanup_enabled()
        new_status = not current
        await self.config.guild(ctx.guild).auto_cleanup_enabled.set(new_status)
        
        status_text = "activat" if new_status else "dezactivat"
        await ctx.send(f"✅ Cleanup-ul automat a fost {status_text}")
    
    @server.command(name="checkcleanup")
    @checks.is_owner()
    async def manual_cleanup_check(self, ctx):
        """Execută manual verificarea pentru cleanup (doar pentru testare)"""
        await ctx.send("🔄 Încep verificarea manuală a utilizatorilor inactivi...")
        await self._check_inactive_users()
        await ctx.send("✅ Verificarea a fost completată!")
    
    @server.command(name="removeserver")
    @checks.is_owner()
    async def remove_server(self, ctx, nume_server: str):
        """Elimină un server Jellyfin"""
        servers = await self.config.servers()
        
        if nume_server not in servers:
            await ctx.send(f"❌ Serverul **{nume_server}** nu există.")
            return
        
        del servers[nume_server]
        await self.config.servers.set(servers)
        
        # Elimină și rolul asociat dacă există
        server_roles = await self.config.guild(ctx.guild).server_roles()
        if nume_server in server_roles:
            del server_roles[nume_server]
            await self.config.guild(ctx.guild).server_roles.set(server_roles)
        
        await ctx.send(f"✅ Serverul **{nume_server}** a fost eliminat.")
    
    @server.command(name="listservers")
    @checks.is_owner()
    async def list_servers(self, ctx):
        """Afișează lista serverelor Jellyfin configurate"""
        servers = await self.config.servers()
        
        if not servers:
            await ctx.send("Nu există servere Jellyfin configurate.")
            return
        
        server_roles = await self.config.guild(ctx.guild).server_roles()
        server_list = []
        
        for name, config in servers.items():
            role_info = ""
            if name in server_roles:
                role = ctx.guild.get_role(server_roles[name])
                role_info = f" | Rol: {role.mention if role else 'Rol șters'}"
            
            server_list.append(f"**{name}**: {config['url']}{role_info}")
        
        # Informații despre cleanup
        notification_channel_id = await self.config.guild(ctx.guild).notification_channel()
        cleanup_enabled = await self.config.guild(ctx.guild).auto_cleanup_enabled()
        
        embed = discord.Embed(title="🖥️ Servere Jellyfin configurate", color=0x3498db)
        embed.description = "\n".join(server_list)
        
        cleanup_info = f"**Cleanup automat:** {'✅ Activat' if cleanup_enabled else '❌ Dezactivat'}\n"
        if notification_channel_id:
            channel = ctx.guild.get_channel(notification_channel_id)
            cleanup_info += f"**Canal notificări:** {channel.mention if channel else 'Canal șters'}"
        else:
            cleanup_info += "**Canal notificări:** Nu este setat"
        
        embed.add_field(name="⚙️ Configurația Cleanup", value=cleanup_info, inline=False)
        
        await ctx.send(embed=embed)
    
    @server.command(name="setrole")
    @checks.admin_or_permissions(manage_roles=True)
    async def set_role(self, ctx, nume_server: str, rol: discord.Role):
        """Setează rolul pentru un server Jellyfin"""
        servers = await self.config.servers()
        
        if nume_server not in servers:
            await ctx.send(f"❌ Serverul **{nume_server}** nu există.")
            return
        
        server_roles = await self.config.guild(ctx.guild).server_roles()
        server_roles[nume_server] = rol.id
        await self.config.guild(ctx.guild).server_roles.set(server_roles)
        
        await ctx.send(f"✅ Rolul {rol.mention} a fost setat pentru serverul **{nume_server}**.")
    
    @server.command(name="removerole")
    @checks.admin_or_permissions(manage_roles=True)
    async def remove_role(self, ctx, nume_server: str):
        """Elimină rolul pentru un server Jellyfin"""
        server_roles = await self.config.guild(ctx.guild).server_roles()
        
        if nume_server not in server_roles:
            await ctx.send(f"❌ Serverul **{nume_server}** nu are rol atribuit.")
            return
        
        del server_roles[nume_server]
        await self.config.guild(ctx.guild).server_roles.set(server_roles)
        
        await ctx.send(f"✅ Rolul a fost eliminat pentru serverul **{nume_server}**.")
    
    @server.command(name="enable")
    @checks.admin_or_permissions(manage_guild=True)
    async def enable_jellyfin(self, ctx):
        """Activează comenzile Jellyfin pe acest server Discord"""
        await self.config.guild(ctx.guild).enabled.set(True)
        await ctx.send("✅ Comenzile Jellyfin au fost activate pe acest server.")
    
    @server.command(name="disable")
    @checks.admin_or_permissions(manage_guild=True)
    async def disable_jellyfin(self, ctx):
        """Dezactivează comenzile Jellyfin pe acest server Discord"""
        await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send("✅ Comenzile Jellyfin au fost dezactivate pe acest server.")
    
    @server.command(name="resetusers")
    @checks.is_owner()
    async def reset_users(self, ctx):
        """
        Șterge TOATE înregistrările de utilizatori din baza de date
        
        ⚠️ ATENȚIE: Această comandă este IREVERSIBILĂ!
        Va șterge complet istoricul tuturor utilizatorilor Jellyfin din tracking.
        """
        # Obține numărul actual de utilizatori
        users = await self.config.users()
        total_users = sum(len(servers) for servers in users.values())
        total_discord_users = len(users)
        
        if total_users == 0:
            await ctx.send("✅ Nu există utilizatori în baza de date.")
            return
        
        # Creează embed de avertizare
        warning_embed = discord.Embed(
            title="⚠️ AVERTIZARE - Reset Complet Utilizatori",
            color=0xff0000,
            description="Ești pe cale să ștergi **COMPLET** toate înregistrările de utilizatori din baza de date!"
        )
        
        warning_embed.add_field(
            name="📊 Ce va fi șters:",
            value=f"• **{total_discord_users}** utilizatori Discord\n"
                  f"• **{total_users}** conturi Jellyfin\n"
                  f"• Tot istoricul de tracking\n"
                  f"• Toate statusurile (activ/șters)",
            inline=False
        )
        
        warning_embed.add_field(
            name="⚠️ Important:",
            value="• Această acțiune **NU** șterge utilizatorii de pe serverele Jellyfin\n"
                  f"• Șterge doar tracking-ul din baza de date a botului\n"
                  f"• **Această acțiune este IREVERSIBILĂ**",
            inline=False
        )
        
        warning_embed.add_field(
            name="✅ Pentru a confirma:",
            value="Scrie `CONFIRM DELETE ALL` în următoarele 30 de secunde",
            inline=False
        )
        
        warning_embed.set_footer(text="Ai 30 de secunde să confirmi sau operațiunea va fi anulată")
        
        await ctx.send(embed=warning_embed)
        
        # Așteaptă confirmare
        def check(m):
            return m.author == ctx.author and m.channel == ctx.channel and m.content == "CONFIRM DELETE ALL"
        
        try:
            await self.bot.wait_for('message', timeout=30.0, check=check)
        except asyncio.TimeoutError:
            await ctx.send("❌ Operațiune anulată - timeout.")
            return
        
        # Efectuează resetul
        await self.config.users.set({})
        
        # Creează embed de confirmare
        success_embed = discord.Embed(
            title="✅ Reset Complet Efectuat",
            color=0x00ff00,
            description="Toate înregistrările de utilizatori au fost șterse din baza de date"
        )
        
        success_embed.add_field(
            name="📊 Statistici ștergere:",
            value=f"• {total_discord_users} utilizatori Discord\n"
                  f"• {total_users} conturi Jellyfin\n"
                  f"• Baza de date a fost resetată complet",
            inline=False
        )
        
        success_embed.add_field(
            name="ℹ️ Notă:",
            value="Utilizatorii de pe serverele Jellyfin **NU** au fost afectați.\n"
                  "Doar tracking-ul local a fost șters.",
            inline=False
        )
        
        success_embed.set_footer(text=f"Reset efectuat de {ctx.author}")
        
        await ctx.send(embed=success_embed)
        
        log.info(f"Reset complet utilizatori efectuat de {ctx.author} - {total_users} conturi șterse")
    
    @server.command(name="curataorfani", aliases=["cleanuporphans"])
    @checks.is_owner()
    async def cleanup_orphaned_users(self, ctx, nume_server: str = None):
        """
        Șterge din baza de date a botului utilizatorii care nu mai există pe serverul Jellyfin
        (de exemplu userii șterși manual direct din Jellyfin, nu prin bot)

        Usage: .server curataorfani [nume_server]
        Dacă nu specifici un server, sunt verificate TOATE serverele configurate.
        """
        servers_config = await self.config.servers()

        if not servers_config:
            await ctx.send("❌ Nu există servere Jellyfin configurate.")
            return

        if nume_server:
            if nume_server not in servers_config:
                await ctx.send(f"❌ Serverul **{nume_server}** nu există.")
                return
            servers_to_check = {nume_server: servers_config[nume_server]}
        else:
            servers_to_check = servers_config

        await ctx.send(f"🔄 Verific utilizatorii de pe {len(servers_to_check)} server(e)...")

        users_data = await self.config.users()

        # orphans: list of (discord_user_id, server_name, jellyfin_username)
        orphans = []

        for server_name, server_config in servers_to_check.items():
            token = await self._get_jellyfin_auth_token(
                server_config["url"],
                server_config["admin_user"],
                server_config["admin_password"]
            )

            if not token:
                await ctx.send(f"⚠️ Nu m-am putut conecta la **{server_name}**, skip.")
                continue

            real_users = await self._get_jellyfin_users(server_config["url"], token)

            if real_users is None:
                await ctx.send(f"⚠️ Nu am putut obține lista de utilizatori de pe **{server_name}**, skip.")
                continue

            real_ids = {u.get("Id") for u in real_users}

            for discord_user_id, user_servers in users_data.items():
                if server_name not in user_servers:
                    continue

                for jellyfin_username, info in user_servers[server_name].items():
                    jellyfin_id = info.get("jellyfin_id")
                    # Considerăm orfan dacă nu are id, sau id-ul nu mai există pe server
                    if not jellyfin_id or jellyfin_id not in real_ids:
                        orphans.append((discord_user_id, server_name, jellyfin_username))

        if not orphans:
            await ctx.send("✅ Nu am găsit utilizatori orfani - baza de date este sincronizată cu serverele Jellyfin.")
            return

        # Construiește preview-ul
        preview_lines = []
        for discord_user_id, server_name, jellyfin_username in orphans:
            discord_user = self.bot.get_user(int(discord_user_id))
            discord_tag = str(discord_user) if discord_user else f"ID:{discord_user_id}"
            preview_lines.append(f"• **{jellyfin_username}** ({server_name}) — {discord_tag}")

        embed = discord.Embed(
            title="⚠️ Utilizatori orfani găsiți",
            color=0xffa500,
            description=f"Am găsit **{len(orphans)}** înregistrări în baza de date a botului care nu mai există pe serverele Jellyfin."
        )

        for chunk in pagify("\n".join(preview_lines), page_length=1000):
            embed.add_field(name="\u200b", value=chunk, inline=False)

        embed.add_field(
            name="✅ Pentru a confirma ștergerea din tracking:",
            value="Scrie `CONFIRM CLEANUP` în următoarele 30 de secunde",
            inline=False
        )
        embed.add_field(
            name="ℹ️ Notă",
            value="Această acțiune șterge doar din baza de date a botului. Nu se face nicio modificare pe serverele Jellyfin.",
            inline=False
        )

        await ctx.send(embed=embed)

        def check(m):
            return m.author == ctx.author and m.channel == ctx.channel and m.content == "CONFIRM CLEANUP"

        try:
            await self.bot.wait_for('message', timeout=30.0, check=check)
        except asyncio.TimeoutError:
            await ctx.send("❌ Operațiune anulată - timeout.")
            return

        # Șterge orfanii din tracking
        users_data = await self.config.users()
        affected = set()  # (discord_user_id, server_name) pentru verificare rol

        for discord_user_id, server_name, jellyfin_username in orphans:
            if discord_user_id in users_data and server_name in users_data[discord_user_id]:
                if jellyfin_username in users_data[discord_user_id][server_name]:
                    del users_data[discord_user_id][server_name][jellyfin_username]
                    affected.add((discord_user_id, server_name))

                if not users_data[discord_user_id][server_name]:
                    del users_data[discord_user_id][server_name]

                if not users_data[discord_user_id]:
                    del users_data[discord_user_id]

        await self.config.users.set(users_data)

        # Verifică și elimină rolurile pentru cei care nu mai au conturi active
        for discord_user_id, server_name in affected:
            await self._check_and_remove_role(int(discord_user_id), server_name)

        await ctx.send(f"✅ Am șters **{len(orphans)}** înregistrări orfane din baza de date.")
        log.info(f"Curățare orfani efectuată de {ctx.author} - {len(orphans)} înregistrări șterse")

    @commands.command(name="creeaza")
    async def create_user(self, ctx, nume_server: str, nume_utilizator: str, parola: str):
        """
        Creează un utilizator pe serverul Jellyfin specificat
        
        Usage: .creeaza <nume_server> <nume_utilizator> <parola>
        Exemplu: .creeaza server1 john123 parola456
        """
        # Verifică dacă comenzile sunt activate pe server
        if not await self.config.guild(ctx.guild).enabled():
            await ctx.send("❌ Comenzile Jellyfin nu sunt activate pe acest server Discord.")
            return
        
        # Șterge mesajul original pentru securitate (conține parola)
        try:
            await ctx.message.delete()
        except discord.Forbidden:
            pass
        
        servers = await self.config.servers()
        
        if nume_server not in servers:
            await ctx.send(f"❌ Serverul **{nume_server}** nu există. Servere disponibile: {', '.join(servers.keys())}")
            return
        
        server_config = servers[nume_server]
        
        # Obține token-ul de autentificare
        token = await self._get_jellyfin_auth_token(
            server_config["url"], 
            server_config["admin_user"], 
            server_config["admin_password"]
        )
        
        if not token:
            await ctx.send("❌ Nu s-a putut autentifica pe serverul Jellyfin.")
            return
        
        # Creează utilizatorul
        result = await self._create_jellyfin_user(
            server_config["url"], 
            token, 
            nume_utilizator, 
            parola
        )
        
        if result["success"]:
            # Adaugă la tracking
            await self._add_user_to_tracking(ctx.author.id, nume_server, nume_utilizator, result["user_id"])
            
            # Încearcă să atribuie rolul
            role_assigned = await self._assign_role(ctx.guild, ctx.author, nume_server)
            
            embed = discord.Embed(
                title="✅ Utilizator creat cu succes",
                color=0x00ff00,
                description=f"Utilizatorul **{nume_utilizator}** a fost creat pe serverul **{nume_server}**"
            )
            embed.add_field(name="Server URL", value=server_config["url"], inline=False)
            embed.add_field(name="Nume utilizator", value=nume_utilizator, inline=True)
            embed.add_field(name="Utilizator Discord", value=ctx.author.mention, inline=True)
            embed.add_field(name="Status", value="🟢 Activ", inline=True)
            
            if role_assigned:
                embed.add_field(name="Rol atribuit", value="✅ Da", inline=True)
            else:
                embed.add_field(name="Rol atribuit", value="❌ Nu (verifică configurația)", inline=True)
            
            embed.add_field(name="ℹ️ Notă", value="Utilizatorul va fi șters după 90 de zile de inactivitate (sau după 7 zile dacă nu te conectezi niciodată)", inline=False)
            
            # Trimite mesajul în DM pentru securitate
            try:
                await ctx.author.send(embed=embed)
                await ctx.send(f"✅ Utilizatorul a fost creat! Verifică mesajele private pentru detalii.")
            except discord.Forbidden:
                await ctx.send(embed=embed)
        else:
            await ctx.send(f"❌ Eroare la crearea utilizatorului: {result['error']}")

    @commands.command(name="atribuie", aliases=["assign", "linkuser"])
    @checks.admin_or_permissions(manage_guild=True)
    async def assign_user(self, ctx, utilizator_discord: discord.Member, nume_server: str, nume_utilizator_jellyfin: str):
        """
        Atribuie unui utilizator Discord un cont Jellyfin deja existent pe server
        (util când contul a fost creat manual, direct pe Jellyfin, nu prin bot)

        Usage: .atribuie <@utilizator_discord> <nume_server> <nume_utilizator_jellyfin>
        Exemplu: .atribuie @John server1 john123
        """
        if not await self.config.guild(ctx.guild).enabled():
            await ctx.send("❌ Comenzile Jellyfin nu sunt activate pe acest server Discord.")
            return

        servers_config = await self.config.servers()

        if nume_server not in servers_config:
            await ctx.send(f"❌ Serverul **{nume_server}** nu există.")
            return

        server_config = servers_config[nume_server]

        token = await self._get_jellyfin_auth_token(
            server_config["url"],
            server_config["admin_user"],
            server_config["admin_password"]
        )

        if not token:
            await ctx.send("❌ Nu s-a putut autentifica pe serverul Jellyfin.")
            return

        # Caută utilizatorul direct pe serverul Jellyfin
        jellyfin_user = await self._find_jellyfin_user_by_name(
            server_config["url"], token, nume_utilizator_jellyfin
        )

        if not jellyfin_user:
            await ctx.send(
                f"❌ Nu am găsit niciun utilizator **{nume_utilizator_jellyfin}** pe serverul **{nume_server}**.\n"
                f"Verifică dacă numele este scris corect (trebuie să existe deja pe Jellyfin)."
            )
            return

        jellyfin_id = jellyfin_user.get("Id")
        jellyfin_real_name = jellyfin_user.get("Name")

        # Verifică dacă acest cont Jellyfin este deja atribuit altcuiva
        existing_link = await self._get_user_by_jellyfin_username(jellyfin_real_name)
        if existing_link:
            if existing_link["discord_user_id"] == utilizator_discord.id and existing_link["server_name"] == nume_server:
                await ctx.send(f"ℹ️ Contul **{jellyfin_real_name}** este deja atribuit lui {utilizator_discord.mention}.")
                return
            else:
                existing_discord_user = self.bot.get_user(existing_link["discord_user_id"])
                existing_tag = str(existing_discord_user) if existing_discord_user else f"ID:{existing_link['discord_user_id']}"
                await ctx.send(
                    f"❌ Contul **{jellyfin_real_name}** de pe **{nume_server}** este deja atribuit altui utilizator ({existing_tag}).\n"
                    f"Șterge mai întâi atribuirea existentă dacă vrei să îl reasignezi."
                )
                return

        # Adaugă la tracking
        await self._add_user_to_tracking(utilizator_discord.id, nume_server, jellyfin_real_name, jellyfin_id)

        # Încearcă să atribuie rolul
        role_assigned = await self._assign_role(ctx.guild, utilizator_discord, nume_server)

        embed = discord.Embed(
            title="✅ Utilizator atribuit cu succes",
            color=0x00ff00,
            description=f"Contul Jellyfin **{jellyfin_real_name}** de pe **{nume_server}** a fost legat de {utilizator_discord.mention}"
        )
        embed.add_field(name="Server", value=nume_server, inline=True)
        embed.add_field(name="Utilizator Jellyfin", value=jellyfin_real_name, inline=True)
        embed.add_field(name="Utilizator Discord", value=utilizator_discord.mention, inline=True)
        embed.add_field(name="Rol atribuit", value="✅ Da" if role_assigned else "❌ Nu (verifică configurația)", inline=True)
        embed.set_footer(text=f"Atribuit de {ctx.author}")

        await ctx.send(embed=embed)
        log.info(f"{ctx.author} a atribuit contul Jellyfin {jellyfin_real_name} ({nume_server}) utilizatorului {utilizator_discord}")

    @commands.command(name="utilizator", aliases=["user"])
    async def user_info(self, ctx, utilizator: Union[discord.Member, str]):
        """
        Afișează informații despre utilizatori Jellyfin
        
        Usage: .utilizator <@utilizator_discord sau nume_jellyfin>
        Exemplu: .utilizator @John sau john123
        """
        if not await self.config.guild(ctx.guild).enabled():
            await ctx.send("❌ Comenzile Jellyfin nu sunt activate pe acest server Discord.")
            return
        
        users_data = await self.config.users()
        servers_data = await self.config.servers()
        
        if isinstance(utilizator, discord.Member):
            # Caută după utilizatorul Discord
            user_id_str = str(utilizator.id)
            
            if user_id_str not in users_data or not users_data[user_id_str]:
                await ctx.send(f"❌ {utilizator.mention} nu are utilizatori Jellyfin creați.")
                return
            
            embed = discord.Embed(
                title="👤 Utilizatori Jellyfin",
                color=0x3498db,
                description=f"Utilizatori activi creați de {utilizator.mention}"
            )
            
            total_active_users = 0
            has_any_server = False
            
            for server_name, server_users in users_data[user_id_str].items():
                if server_name in servers_data:
                    server_url = servers_data[server_name]["url"]
                    
                    # Filtrează doar utilizatorii activi
                    active_users_list = []
                    for username, user_info in server_users.items():
                        status = user_info.get("status", "active")
                        if status == "active":
                            active_users_list.append(f"🟢 {username}")
                            total_active_users += 1
                    
                    # Adaugă field-ul doar dacă sunt utilizatori activi
                    if active_users_list:
                        has_any_server = True
                        embed.add_field(
                            name=f"🖥️ {server_name}",
                            value=f"**URL:** {server_url}\n**Utilizatori activi:**\n" + "\n".join(active_users_list),
                            inline=False
                        )
            
            # Verifică dacă are vreun utilizator activ
            if not has_any_server or total_active_users == 0:
                await ctx.send(f"❌ {utilizator.mention} nu are utilizatori Jellyfin activi.")
                return
            
            # Footer cu statistici
            embed.set_footer(text=f"Total utilizatori activi: {total_active_users}")
            
        else:
            # Caută după username-ul Jellyfin
            user_info = await self._get_user_by_jellyfin_username(utilizator)
            
            if not user_info:
                await ctx.send(f"❌ Utilizatorul Jellyfin **{utilizator}** nu a fost găsit.")
                return
            
            discord_user = self.bot.get_user(user_info["discord_user_id"])
            if not discord_user:
                try:
                    discord_user = await self.bot.fetch_user(user_info["discord_user_id"])
                except discord.NotFound:
                    discord_user_name = f"Utilizator necunoscut (ID: {user_info['discord_user_id']})"
                else:
                    discord_user_name = str(discord_user)
            else:
                discord_user_name = str(discord_user)
            
            server_url = servers_data.get(user_info["server_name"], {}).get("url", "URL necunoscut")
            created_at = datetime.fromisoformat(user_info["created_at"]).strftime("%d.%m.%Y %H:%M")
            
            # Utilizatorul este mereu activ (funcția returnează doar activi)
            embed = discord.Embed(
                title="🔍 Informații utilizator Jellyfin",
                color=0x00ff00,
                description=f"Detalii pentru utilizatorul **{utilizator}**"
            )
            
            embed.add_field(name="👤 Utilizator Discord", value=discord_user_name, inline=True)
            embed.add_field(name="📊 Status", value="🟢 Activ", inline=True)
            embed.add_field(name="🖥️ Server", value=user_info["server_name"], inline=True)
            embed.add_field(name="🌐 URL Server", value=server_url, inline=False)
            embed.add_field(name="📅 Creat la", value=created_at, inline=True)
            
            # Calculează zilele de inactivitate
            created_date = datetime.fromisoformat(user_info["created_at"])
            days_since_creation = (datetime.now() - created_date).days
            
            if days_since_creation >= 90:
                embed.add_field(name="⚠️ Atenție", value="Acest utilizator ar trebui să fie șters pentru inactivitate (>90 zile)", inline=False)
            
            # Caută și alți utilizatori activi de pe același server Discord
            user_id_str = str(user_info["discord_user_id"])
            if user_id_str in users_data:
                all_servers = []
                total_active_accounts = 0
                for srv_name, srv_users in users_data[user_id_str].items():
                    # Numără doar utilizatorii activi
                    active_count = sum(1 for u in srv_users.values() if u.get("status", "active") == "active")
                    
                    # Adaugă serverul doar dacă are utilizatori activi
                    if active_count > 0:
                        all_servers.append(f"• {srv_name} (🟢{active_count})")
                        total_active_accounts += active_count
                
                if len(all_servers) > 1:
                    embed.add_field(
                        name="📋 Toate serverele utilizatorului",
                        value="\n".join(all_servers),
                        inline=False
                    )
                    embed.set_footer(text=f"Total conturi active: {total_active_accounts}")
        
        await ctx.send(embed=embed)
