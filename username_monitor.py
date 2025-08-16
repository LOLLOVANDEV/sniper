"""
Username availability monitor
"""

import asyncio
import logging
from typing import List, Dict, Tuple
from telethon import TelegramClient
from telethon.errors import UsernameNotOccupiedError, FloodWaitError
from database import DatabaseManager

logger = logging.getLogger(__name__)

class UsernameMonitor:
    def __init__(self, db_manager: DatabaseManager):
        self.db = db_manager
        self.monitoring = False
        self.monitor_task = None

    async def check_username_availability(self, client: TelegramClient, username: str, client_id: str = None) -> bool:
        """Check if a username is available"""
        try:
            # Try to get entity by username
            await client.get_entity(f"@{username}")
            return False  # Username is taken
        except UsernameNotOccupiedError:
            return True   # Username is available
        except FloodWaitError as e:
            logger.warning(f"Flood wait error for client {client_id}: {e.seconds} seconds - REMOVING FROM MONITORING")
            # Signal that this client should be removed (we'll raise a special exception)
            raise FloodWaitError(f"REMOVE_CLIENT:{client_id}:{e.seconds}")
        except ValueError as e:
            # Check if it's the "No user has X as username" error which means it's available
            if "No user has" in str(e) and "as username" in str(e):
                logger.info(f"Username @{username} is available!")
                return True
            logger.error(f"ValueError checking username @{username}: {e}")
            return False
        except Exception as e:
            # Check for other indicators that username is available
            error_msg = str(e).lower()
            if any(indicator in error_msg for indicator in ["no user", "not found", "does not exist"]):
                logger.info(f"Username @{username} appears to be available (error: {e})")
                return True
            logger.error(f"Error checking username @{username}: {e}")
            return False

    def distribute_usernames(self, usernames: List[str], client_count: int) -> List[List[str]]:
        """Distribute usernames among available clients"""
        if client_count == 0:
            return []

        if len(usernames) == 0:
            return [[] for _ in range(client_count)]

        # Sort usernames for consistent distribution
        sorted_usernames = sorted(usernames)
        chunks = [[] for _ in range(client_count)]

        # Distribuzione equa degli username
        usernames_per_client = len(usernames) // client_count
        extra_usernames = len(usernames) % client_count

        username_index = 0
        for client_index in range(client_count):
            # Ogni client riceve almeno usernames_per_client username
            for _ in range(usernames_per_client):
                if username_index < len(usernames):
                    chunks[client_index].append(sorted_usernames[username_index])
                    username_index += 1
            
            # I primi extra_usernames client ricevono un username in più
            if client_index < extra_usernames:
                if username_index < len(usernames):
                    chunks[client_index].append(sorted_usernames[username_index])
                    username_index += 1

        # Log detailed distribution
        logger.info(f"📋 Distribuzione dettagliata di {len(usernames)} username tra {client_count} client:")
        for i, chunk in enumerate(chunks):
            logger.info(f"  Client {i+1}: {len(chunk)} username → {chunk}")

        return chunks

    async def monitor_username_batch(self, client: TelegramClient, usernames: List[str],
                                   check_interval: int, client_id: str) -> List[Tuple[str, str]]:
        """Monitor a batch of usernames with one client"""
        available_usernames = []

        logger.info(f"Client {client_id} monitoring {len(usernames)} usernames: {usernames}")

        for username in usernames:
            # Check if monitoring should stop
            if not self.monitoring:
                break
                
            try:
                if await self.check_username_availability(client, username, client_id):
                    logger.info(f"🎯 FOUND AVAILABLE: @{username} by {client_id}")
                    available_usernames.append((username, client_id))
                else:
                    logger.debug(f"Username @{username} is taken")

                # Update last checked in database
                self.db.update_username_check(username)

                # Wait between checks in small increments to allow quick stop
                if check_interval > 0:
                    for _ in range(check_interval):
                        if not self.monitoring:
                            break
                        await asyncio.sleep(1)

            except Exception as e:
                logger.error(f"Error monitoring @{username}: {e}")
                continue

        return available_usernames

    async def start_monitoring(self, clients: Dict[str, TelegramClient],
                             found_callback=None) -> None:
        """Start monitoring usernames with multiple clients in pairs"""
        if self.monitoring:
            logger.warning("Monitoring already running")
            return

        self.monitoring = True
        logger.info("Starting username monitoring...")

        # Filter out disconnected clients
        active_clients = {}
        for phone, client in clients.items():
            try:
                if client.is_connected():
                    active_clients[phone] = client
                else:
                    logger.warning(f"Client {phone} is disconnected, excluding from monitoring")
            except Exception as e:
                logger.warning(f"Client {phone} has connection issues, excluding: {e}")

        if not active_clients:
            logger.error("No active clients available for monitoring")
            return

        client_list = list(active_clients.items())
        client_count = len(client_list)

        logger.info(f"Using {client_count} active clients out of {len(clients)} total clients")

        if client_count == 0:
            logger.warning("No active clients for monitoring")
            return

        # Get configuration
        check_interval = int(self.db.get_config('check_interval', '30'))
        pair_delay = int(self.db.get_config('pair_delay', '60'))

        logger.info(f"Monitoring with {client_count} clients, "
                   f"check interval: {check_interval}s, pair delay: {pair_delay}s")

        while self.monitoring:
            try:
                # Get current usernames to monitor
                usernames = self.db.get_active_usernames()

                if not usernames:
                    logger.info("No usernames to monitor. Waiting...")
                    await asyncio.sleep(30)
                    continue

                # Distribute usernames among clients
                username_chunks = self.distribute_usernames(usernames, client_count)

                # Log distribution details
                logger.info(f"📊 Distribuzione username tra {client_count} client:")
                for i, (phone, _) in enumerate(client_list):
                    chunk = username_chunks[i] if i < len(username_chunks) else []
                    logger.info(f"  {phone}: {len(chunk)} username → {chunk}")

                logger.info(f"✅ Tutti i {len(usernames)} username sono stati distribuiti tra i client attivi")

                # Usa tutti i client che hanno username assegnati
                active_client_indices = [i for i in range(client_count) if username_chunks[i]]

                if not active_client_indices:
                    logger.warning("No clients have usernames assigned")
                    await asyncio.sleep(30)
                    continue

                logger.info(f"🎯 Usando {len(active_client_indices)} client attivi per il monitoraggio")

                current_index = 0
                round_counter = 0
                
                while self.monitoring:
                    # Check if monitoring should stop
                    if not self.monitoring:
                        break
                        
                    # Get current active client
                    client_index = active_client_indices[current_index]
                    phone, client = client_list[client_index]
                    usernames_to_check = username_chunks[client_index]

                    logger.info(f"🔄 Turno di {phone} - Controllando {len(usernames_to_check)} username: {usernames_to_check}")

                    # Check this client's usernames
                    try:
                        results = await self.monitor_username_batch(
                            client, usernames_to_check, check_interval, phone
                        )

                        # Process any found usernames
                        for username, finder_client_id in results:
                            if found_callback:
                                await found_callback(username, finder_client_id, active_clients)

                    except FloodWaitError as e:
                        if "REMOVE_CLIENT:" in str(e):
                            client_to_remove = str(e).split(":")[1]
                            wait_time = str(e).split(":")[2]
                            logger.error(f"🚫 REMOVING CLIENT {client_to_remove} from monitoring due to flood wait ({wait_time}s)")
                            
                            # Remove client from active_clients
                            if client_to_remove in active_clients:
                                del active_clients[client_to_remove]
                            
                            # Remove from client_list
                            client_list = [(p, c) for p, c in client_list if p != client_to_remove]
                            
                            # Redistribute usernames among remaining clients
                            if client_list:
                                logger.info(f"📋 Ridistribuendo username tra {len(client_list)} client rimanenti...")
                                username_chunks = self.distribute_usernames(usernames, len(client_list))
                                active_client_indices = [i for i in range(len(client_list)) if i < len(username_chunks) and username_chunks[i]]
                                current_index = 0  # Reset to first client
                                break  # Break to restart the round with new distribution
                            else:
                                logger.error("❌ Nessun client rimasto per il monitoraggio!")
                                self.monitoring = False
                                return
                        else:
                            logger.error(f"Flood wait error in client {phone}: {e}")
                    except Exception as e:
                        logger.error(f"Error in client {phone}: {e}")

                    # Move to next active client (round-robin)
                    current_index = (current_index + 1) % len(active_client_indices)

                    # If we completed a full round, wait before starting next round
                    if current_index == 0:
                        round_counter += 1
                        if pair_delay > 0 and self.monitoring:
                            logger.info(f"🔄 Completato giro {round_counter}. Aspettando {pair_delay}s prima del prossimo giro...")
                            
                            # Wait in small increments to allow quick stop
                            for _ in range(pair_delay):
                                if not self.monitoring:
                                    break
                                await asyncio.sleep(1)

                        # Re-check for username changes
                        new_usernames = self.db.get_active_usernames()
                        if new_usernames != usernames:
                            logger.info("📝 Lista username cambiata, ridistribuendo...")
                            break

            except Exception as e:
                logger.error(f"Error in monitoring loop: {e}")
                await asyncio.sleep(30)

    def stop_monitoring(self):
        """Stop the monitoring process"""
        self.monitoring = False
        logger.info("Stopping username monitoring...")

    def is_monitoring(self) -> bool:
        """Check if monitoring is active"""
        return self.monitoring