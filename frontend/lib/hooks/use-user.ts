'use client';

// User profile hooks
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { authApi } from '@/lib/api';
import { useAuthStore } from '@/lib/stores/auth-store';
import { toast } from '@/lib/hooks/use-toast';
import { userKeys } from '@/lib/api/query-keys';
import type { UpdateProfileRequest, ChangePasswordRequest } from '@/types';

// Update user profile
export function useUpdateProfile() {
  const queryClient = useQueryClient();
  const { checkAuth } = useAuthStore();

  return useMutation({
    mutationFn: (data: UpdateProfileRequest) => authApi.updateProfile(data),
    // The request may hold the current password: not kept once no screen shows this mutation.
    gcTime: 0,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: userKeys.all });
      toast.success({ title: 'Profile updated', message: 'Your profile has been saved' });
      // Refresh user data in auth store. Returned, so that the form is "saving" until it can
      // compare what it shows with the account as it is now.
      return checkAuth();
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to update profile', message: error.message });
    },
  });
}

// Change password
export function useChangePassword() {
  return useMutation({
    mutationFn: (data: ChangePasswordRequest) => authApi.changePassword(data),
    // The request holds both passwords: not kept once no screen shows this mutation.
    gcTime: 0,
    onSuccess: () => {
      toast.success({ title: 'Password changed', message: 'Your password has been updated' });
    },
    onError: (error: Error) => {
      toast.error({ title: 'Failed to change password', message: error.message });
    },
  });
}



